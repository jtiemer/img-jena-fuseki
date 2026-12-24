"""Offline unit tests for S3 backup target configuration, WORM metadata, multipart streaming, and CLI (#142)."""

import io
import json
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from perfectly_good_fuseki.backup import (
    MANIFEST_SCHEMA_VERSION,
    BackupConfig,
    BackupConfigError,
    BackupManifest,
    FilesystemTargetConfig,
    PutObjectMetadata,
    S3BackupTarget,
    S3TargetConfig,
    SecretRef,
    TargetError,
    create_target,
    list_backups,
    load_backup_config,
    verify_backup,
)
from perfectly_good_fuseki.backup.pipeline import StreamingBackupEncoder
from perfectly_good_fuseki.cli import main


class _FakeS3Error(RuntimeError):
    """Mimics `botocore.exceptions.ClientError` without requiring network."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _FakeBody:
    """In-memory streaming body matching botocore `StreamingBody` interface."""

    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)
        self.closed = False

    def iter_chunks(self, chunk_size: int = 65536):
        while True:
            chunk = self._stream.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self) -> None:
        self.closed = True
        self._stream.close()


class _FakeS3Client:
    """In-memory S3 client recording all API calls and enforcing optional write-only guards."""

    def __init__(self, *, write_only: bool = False, fail_on_part: int | None = None, fail_abort: bool = False) -> None:
        self.write_only = write_only
        self.fail_on_part = fail_on_part
        self.fail_abort = fail_abort
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.objects: dict[tuple[str, str], bytes] = {}
        self.object_meta: dict[tuple[str, str], dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, Any]] = {}
        self.aborted: list[str] = []
        self.bodies: list[_FakeBody] = []
        self._upload_seq = 0
        self.list_page_size = 2

    def _forbid_non_write(self, op: str) -> None:
        if self.write_only:
            raise AssertionError(f"write-only backup path must NEVER call {op}")

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_object", kwargs))
        bucket, key, body = kwargs["Bucket"], kwargs["Key"], kwargs["Body"]
        if kwargs.get("IfNoneMatch") == "*" and (bucket, key) in self.objects:
            raise _FakeS3Error(412, "PreconditionFailed", "At least one of the pre-conditions did not hold.")
        self.objects[(bucket, key)] = bytes(body)
        self.object_meta[(bucket, key)] = {k: v for k, v in kwargs.items() if k != "Body"}
        return {"ETag": f'"single-{len(body)}"'}

    def create_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("create_multipart_upload", kwargs))
        self._upload_seq += 1
        uid = f"upload-{self._upload_seq}"
        self.uploads[uid] = {"meta": dict(kwargs), "parts": {}}
        return {"UploadId": uid}

    def upload_part(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(
            ("upload_part", {k: v for k, v in kwargs.items() if k != "Body"} | {"Len": len(kwargs["Body"])})
        )
        uid = kwargs["UploadId"]
        part_num = int(kwargs["PartNumber"])
        if self.fail_on_part is not None and part_num == self.fail_on_part:
            raise _FakeS3Error(500, "InternalError", f"simulated upload_part failure on part {part_num}")
        self.uploads[uid]["parts"][part_num] = bytes(kwargs["Body"])
        return {"ETag": f'"etag-p{part_num}"'}

    def complete_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("complete_multipart_upload", kwargs))
        uid = kwargs["UploadId"]
        upload = self.uploads.pop(uid)
        bucket, key = kwargs["Bucket"], kwargs["Key"]
        if kwargs.get("IfNoneMatch") == "*" and (bucket, key) in self.objects:
            raise _FakeS3Error(412, "PreconditionFailed", "At least one of the pre-conditions did not hold.")
        assembled = bytearray()
        for part in kwargs["MultipartUpload"]["Parts"]:
            assembled.extend(upload["parts"][part["PartNumber"]])
        self.objects[(bucket, key)] = bytes(assembled)
        self.object_meta[(bucket, key)] = dict(upload["meta"])
        return {"ETag": '"completed"', "VersionId": "v-mp-1"}

    def put_object_retention(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_object_retention", kwargs))
        bucket, key = kwargs["Bucket"], kwargs["Key"]
        self.object_meta.setdefault((bucket, key), {})["Retention"] = kwargs["Retention"]
        return {}

    def abort_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("abort_multipart_upload", kwargs))
        self.aborted.append(kwargs["UploadId"])
        if self.fail_abort:
            raise _FakeS3Error(403, "AccessDenied", "AbortMultipartUpload denied")
        self.uploads.pop(kwargs["UploadId"], None)
        return {}

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self._forbid_non_write("get_object")
        self.calls.append(("get_object", kwargs))
        pair = (kwargs["Bucket"], kwargs["Key"])
        if pair not in self.objects:
            raise _FakeS3Error(404, "NoSuchKey", f"key {kwargs['Key']} not found")
        body = _FakeBody(self.objects[pair])
        self.bodies.append(body)
        return {"Body": body}

    def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
        self._forbid_non_write("list_objects_v2")
        self.calls.append(("list_objects_v2", kwargs))
        bucket = kwargs["Bucket"]
        prefix = kwargs.get("Prefix", "")
        matching = sorted(key for (b, key) in self.objects if b == bucket and key.startswith(prefix))
        start = int(kwargs["ContinuationToken"]) if kwargs.get("ContinuationToken") else 0
        page = matching[start : start + self.list_page_size]
        next_idx = start + len(page)
        resp: dict[str, Any] = {"Contents": [{"Key": k} for k in page], "IsTruncated": next_idx < len(matching)}
        if resp["IsTruncated"]:
            resp["NextContinuationToken"] = str(next_idx)
        return resp

    def delete_object(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(f"backup/restore target must NEVER call delete_object: {kwargs}")

    def delete_objects(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError(f"backup/restore target must NEVER call delete_objects: {kwargs}")

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        self._forbid_non_write("head_object")
        raise AssertionError(f"unexpected head_object: {kwargs}")


# ── S3TargetConfig Parsing, Precedence & Fail-Closed Validation ──────────────


def test_s3_config_loads_toml_yaml_env_and_cli_precedence(tmp_path: Path) -> None:
    secret_file = tmp_path / "aws.secret"
    secret_file.write_text("file-secret-key\n", encoding="utf-8")

    toml_cfg = tmp_path / "s3-backup.toml"
    toml_cfg.write_text(
        f"""
[target]
type = "s3"
bucket = "fuseki-backups-prod"
region = "eu-central-1"
prefix = "cluster-a"
endpoint_url = "https://s3.internal.example:9000/"
addressing_style = "path"
sse = "aws:kms"
kms_key_id = "arn:aws:kms:eu-central-1:111122223333:key/abc"
access_key_id = "env://BACKUP_AK"
secret_access_key = "file://{secret_file}"
multipart_chunk_size_mb = 16
verify_tls = false
""",
        encoding="utf-8",
    )

    cfg = load_backup_config(config_path=toml_cfg, env={})
    assert isinstance(cfg.target, S3TargetConfig)
    assert cfg.target.bucket == "fuseki-backups-prod"
    assert cfg.target.region == "eu-central-1"
    assert cfg.target.prefix == "cluster-a"
    assert cfg.target.endpoint_url == "https://s3.internal.example:9000"
    assert cfg.target.addressing_style == "path"
    assert cfg.target.sse == "aws:kms"
    assert cfg.target.kms_key_id == "arn:aws:kms:eu-central-1:111122223333:key/abc"
    assert cfg.target.multipart_chunk_size_mb == 16
    assert cfg.target.verify_tls is False
    assert cfg.target.access_key_id is not None
    assert cfg.target.access_key_id.resolve({"BACKUP_AK": "AKIA-TEST"}).get_secret_value() == "AKIA-TEST"
    assert cfg.target.secret_access_key is not None
    assert cfg.target.secret_access_key.resolve().get_secret_value() == "file-secret-key"

    # Env overrides file; CLI overrides env.
    cfg_overridden = load_backup_config(
        config_path=toml_cfg,
        env={
            "PGFUSEKI_BACKUP_S3_BUCKET": "env-bucket",
            "PGFUSEKI_BACKUP_S3_REGION": "us-west-2",
            "PGFUSEKI_BACKUP_S3_MULTIPART_CHUNK_SIZE_MB": "10",
            "PGFUSEKI_BACKUP_S3_VERIFY_TLS": "true",
        },
        cli_overrides={
            "s3_bucket": "cli-bucket",
            "target_prefix": "cli-prefix",
        },
    )
    assert isinstance(cfg_overridden.target, S3TargetConfig)
    assert cfg_overridden.target.bucket == "cli-bucket"
    assert cfg_overridden.target.region == "us-west-2"
    assert cfg_overridden.target.prefix == "cli-prefix"
    assert cfg_overridden.target.multipart_chunk_size_mb == 10
    assert cfg_overridden.target.verify_tls is True

    # Auto-selects S3 target when only PGFUSEKI_BACKUP_S3_BUCKET is supplied without config file.
    auto_cfg = load_backup_config(
        env={
            "PGFUSEKI_BACKUP_S3_BUCKET": "auto-s3-bucket",
            "PGFUSEKI_BACKUP_S3_SSE": "AES256",
        }
    )
    assert isinstance(auto_cfg.target, S3TargetConfig)
    assert auto_cfg.target.bucket == "auto-s3-bucket"
    assert auto_cfg.target.sse == "AES256"

    # YAML config works identically.
    yaml_cfg = tmp_path / "s3-backup.yaml"
    yaml_cfg.write_text(
        """
target:
  type: s3
  bucket: yaml-worm-bucket
  region: us-east-1
  sse: AES256
""",
        encoding="utf-8",
    )
    cfg_yaml = load_backup_config(config_path=yaml_cfg, env={})
    assert isinstance(cfg_yaml.target, S3TargetConfig)
    assert cfg_yaml.target.bucket == "yaml-worm-bucket"
    assert cfg_yaml.target.sse == "AES256"


def test_s3_config_fail_closed_validation(tmp_path: Path) -> None:
    # Plaintext AWS keys in config files must be rejected.
    bad_plaintext = tmp_path / "plaintext.toml"
    bad_plaintext.write_text(
        """
[target]
type = "s3"
bucket = "valid-bucket"
access_key_id = "AKIA-PLAINTEXT"
secret_access_key = "plaintext-secret"
""",
        encoding="utf-8",
    )
    with pytest.raises(BackupConfigError, match="plaintext secrets in config files are rejected"):
        load_backup_config(config_path=bad_plaintext, env={})

    # Unknown key in S3 target fails closed with typo suggestion.
    bad_key = tmp_path / "unknown.toml"
    bad_key.write_text('[target]\ntype = "s3"\nbucket = "valid-bucket"\nbuckett = "typo"\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="Did you mean: bucket"):
        load_backup_config(config_path=bad_key, env={})

    # Missing bucket when target_type=s3.
    with pytest.raises(BackupConfigError, match="target.bucket is required"):
        load_backup_config(env={"PGFUSEKI_BACKUP_TARGET_TYPE": "s3"})

    # Invalid bucket names, KMS without aws:kms, partial credentials, chunk size < 5 MiB.
    with pytest.raises(BackupConfigError, match="invalid target.bucket"):
        S3TargetConfig(bucket="UPPERCASE_INVALID")
    with pytest.raises(BackupConfigError, match="invalid target.bucket"):
        S3TargetConfig(bucket="bad..dots")
    with pytest.raises(BackupConfigError, match="requires target.sse='aws:kms'"):
        S3TargetConfig(bucket="valid-bucket", sse="AES256", kms_key_id="alias/my-key")
    with pytest.raises(BackupConfigError, match="must be set together"):
        S3TargetConfig(bucket="valid-bucket", access_key_id=SecretRef("env", "AWS_ACCESS_KEY_ID"))
    with pytest.raises(BackupConfigError, match="session_token requires"):
        S3TargetConfig(bucket="valid-bucket", session_token=SecretRef("env", "AWS_SESSION_TOKEN"))
    with pytest.raises(BackupConfigError, match="must be >= 5"):
        S3TargetConfig(bucket="valid-bucket", multipart_chunk_size_mb=4)
    with pytest.raises(BackupConfigError, match="must start with http:// or https://"):
        S3TargetConfig(bucket="valid-bucket", endpoint_url="ftp://invalid")

    # Switching from S3 file back to filesystem via CLI override works cleanly.
    s3_file = tmp_path / "switch.toml"
    s3_file.write_text('[target]\ntype = "s3"\nbucket = "orig-bucket"\n', encoding="utf-8")
    switched = load_backup_config(
        config_path=s3_file,
        env={},
        cli_overrides={"target_type": "filesystem", "target_dir": str(tmp_path / "local")},
    )
    assert isinstance(switched.target, FilesystemTargetConfig)
    assert switched.target.path == tmp_path / "local"


# ── Write-Only Posture, Object Lock WORM, Tags & SSE ─────────────────────────


def test_s3_target_single_part_write_only_worm_tags_and_sse() -> None:
    fake = _FakeS3Client(write_only=True)
    cfg = S3TargetConfig(
        bucket="worm-backups",
        region="eu-central-1",
        prefix="prod",
        sse="aws:kms",
        kms_key_id="arn:aws:kms:eu-central-1:123456789012:key/test",
    )
    target = S3BackupTarget(cfg, client=fake)
    assert not hasattr(target, "delete")
    assert target.target_type == "s3"
    assert target.bucket == "worm-backups"
    assert target.prefix == "prod"

    retain_until = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
    meta = PutObjectMetadata(
        content_type="application/zstd",
        tier="monthly",
        dataset="default",
        retain_until=retain_until,
        lock_mode="COMPLIANCE",
        storage_class="GLACIER_IR",
        extra_tags={"env": "prod", "tier": "cannot-override"},
    )
    written = target.put_stream("prod/default/2026/12/22/snap.nq.zst", [b"hello ", b"world"], meta)
    assert written == 11

    # Strictly single PutObject call; never delete/get/head/list.
    assert [op for op, _ in fake.calls] == ["put_object"]
    put_kwargs = fake.calls[0][1]
    assert put_kwargs["Bucket"] == "worm-backups"
    assert put_kwargs["Key"] == "prod/default/2026/12/22/snap.nq.zst"
    assert put_kwargs["ContentType"] == "application/zstd"
    assert put_kwargs["StorageClass"] == "GLACIER_IR"
    assert put_kwargs["ServerSideEncryption"] == "aws:kms"
    assert put_kwargs["SSEKMSKeyId"] == "arn:aws:kms:eu-central-1:123456789012:key/test"
    assert put_kwargs["ObjectLockMode"] == "COMPLIANCE"
    assert put_kwargs["ObjectLockRetainUntilDate"] == retain_until
    assert put_kwargs["IfNoneMatch"] == "*"
    assert dict(urllib.parse.parse_qsl(put_kwargs["Tagging"])) == {
        "tier": "monthly",
        "dataset": "default",
        "env": "prod",
    }

    # Create-only guard (#180): overwriting an existing key fails closed with HTTP 412 PreconditionFailed.
    with pytest.raises(TargetError, match="HTTP 412 PreconditionFailed"):
        target.put_bytes("prod/default/2026/12/22/snap.nq.zst", b"overwrite-attempt", meta)
    assert fake.objects[("worm-backups", "prod/default/2026/12/22/snap.nq.zst")] == b"hello world"

    # lock_mode=NONE omits ObjectLock headers cleanly.
    unlocked_meta = PutObjectMetadata(
        content_type="application/json", tier="daily", dataset="default", lock_mode="NONE"
    )
    target.put_bytes("prod/default/2026/12/22/snap.nq.zst.manifest.json", b"{}", unlocked_meta)
    unlocked_kwargs = fake.calls[-1][1]
    assert "ObjectLockMode" not in unlocked_kwargs
    assert "ObjectLockRetainUntilDate" not in unlocked_kwargs

    # lock_mode != NONE without retain_until fails closed.
    bad_meta = PutObjectMetadata(
        content_type="application/zstd",
        tier="weekly",
        dataset="default",
        retain_until=None,
        lock_mode="GOVERNANCE",
    )
    with pytest.raises(TargetError, match="requires a non-null retain_until"):
        target.put_bytes("prod/default/bad.nq.zst", b"x", bad_meta)


# ── Streaming Multipart Upload & Mid-Stream Abort Handling ───────────────────


def test_s3_target_streaming_multipart_upload_and_failure_abort() -> None:
    part_size = 5 * 1024 * 1024  # 5 MiB minimum S3 part size
    fake = _FakeS3Client(write_only=True)
    cfg = S3TargetConfig(bucket="multi-bucket", sse="AES256", multipart_chunk_size_mb=5)
    target = S3BackupTarget(cfg, client=fake)

    retain_until = datetime.now(UTC) + timedelta(days=28)
    meta = PutObjectMetadata(
        content_type="application/zstd",
        tier="weekly",
        dataset="default",
        retain_until=retain_until,
        lock_mode="COMPLIANCE",
        storage_class="STANDARD_IA",
    )

    # Stream 11 MiB in 1 MiB chunks -> expects 3 parts (5 MiB, 5 MiB, 1 MiB).
    one_mib = b"A" * (1024 * 1024)
    chunks = [one_mib for _ in range(11)]
    total = target.put_stream("default/2026/12/22/big.nq.zst", chunks, meta)
    assert total == 11 * 1024 * 1024

    ops = [op for op, _ in fake.calls]
    assert ops == [
        "create_multipart_upload",
        "upload_part",
        "upload_part",
        "upload_part",
        "complete_multipart_upload",
        "put_object_retention",
    ]
    ret_kwargs = fake.calls[-1][1]
    assert ret_kwargs["VersionId"] == "v-mp-1"
    assert ret_kwargs["Retention"] == {"Mode": "COMPLIANCE", "RetainUntilDate": retain_until}
    init_kwargs = fake.calls[0][1]
    assert init_kwargs["ObjectLockMode"] == "COMPLIANCE"
    assert init_kwargs["ObjectLockRetainUntilDate"] == retain_until
    assert init_kwargs["ServerSideEncryption"] == "AES256"
    assert init_kwargs["StorageClass"] == "STANDARD_IA"
    assert dict(urllib.parse.parse_qsl(init_kwargs["Tagging"])) == {"tier": "weekly", "dataset": "default"}

    part_lens = [kw["Len"] for op, kw in fake.calls if op == "upload_part"]
    assert part_lens == [part_size, part_size, 1024 * 1024]
    complete_kwargs = next(kw for op, kw in fake.calls if op == "complete_multipart_upload")
    assert complete_kwargs["IfNoneMatch"] == "*"
    assert fake.objects[("multi-bucket", "default/2026/12/22/big.nq.zst")] == one_mib * 11

    # Create-only guard on multipart completion rejects overwriting an existing key (#180).
    with pytest.raises(TargetError, match="HTTP 412 PreconditionFailed"):
        target.put_stream("default/2026/12/22/big.nq.zst", chunks, meta)

    # Failure during part 2 triggers best-effort abort; even if abort raises AccessDenied, original error wins.
    failing_fake = _FakeS3Client(write_only=True, fail_on_part=2, fail_abort=True)
    failing_target = S3BackupTarget(cfg, client=failing_fake)
    with pytest.raises(TargetError, match="UploadPart #2.*HTTP 500 InternalError"):
        failing_target.put_stream("default/2026/12/22/fail.nq.zst", chunks, meta)
    assert failing_fake.aborted == ["upload-1"]


# ── Paginated Manifest Listing, Streaming Read & Verify Round-Trip ───────────


def test_s3_target_list_manifests_paginated_and_verify_roundtrip() -> None:
    fake = _FakeS3Client(write_only=False)
    fake.list_page_size = 1  # Force multi-page ContinuationToken loop.
    s3_cfg = S3TargetConfig(bucket="dr-bucket", prefix="cluster")
    target = S3BackupTarget(s3_cfg, client=fake)
    backup_cfg = BackupConfig(target=s3_cfg)

    def _put_backup(dataset: str, created_at: str, nquads: bytes) -> str:
        enc = StreamingBackupEncoder(backup_cfg.pipeline)
        payload = b"".join(enc.encode([nquads]))
        stats = enc.stats
        payload_key = f"cluster/{dataset}/2026/12/22/{dataset}_{created_at.replace(':', '')}_daily.nq.zst"
        manifest_key = f"{payload_key}.manifest.json"
        meta = PutObjectMetadata(content_type="application/zstd", tier="daily", dataset=dataset)
        target.put_bytes(payload_key, payload, meta)
        manifest = BackupManifest(
            schema_version=MANIFEST_SCHEMA_VERSION,
            dataset=dataset,
            created_at=created_at,
            tier="daily",
            source_mode="http-stream",
            format="n-quads",
            compression="zstd",
            compression_level=6,
            encryption="none",
            plaintext_sha256=stats.plaintext_sha256,
            payload_sha256=stats.payload_sha256,
            plaintext_bytes=stats.plaintext_bytes,
            payload_bytes=stats.payload_bytes,
            quad_count=stats.quad_count,
            fuseki_version="6.4.0",
            retain_until="2026-12-29T00:00:00Z",
            payload_key=payload_key,
        )
        target.put_bytes(
            manifest_key,
            manifest.to_json_bytes(),
            PutObjectMetadata(content_type="application/json", tier="daily", dataset=dataset),
        )
        return manifest_key

    mk_old = _put_backup("default", "2026-12-21T01:00:00Z", b'<http://ex/1> <http://ex/p> "old" .\n')
    mk_new = _put_backup("default", "2026-12-22T01:00:00Z", b'<http://ex/2> <http://ex/p> "new" .\n')
    mk_other = _put_backup("analytics", "2026-12-22T02:00:00Z", b'<http://ex/3> <http://ex/p> "other" .\n')

    all_entries = list_backups(backup_cfg, target=target)
    assert [e.manifest_key for e in all_entries] == [mk_other, mk_new, mk_old]

    default_entries = list_backups(backup_cfg, target=target, dataset="default")
    assert [e.manifest_key for e in default_entries] == [mk_new, mk_old]

    verified = verify_backup(backup_cfg, target=target, dataset="default")
    assert verified.manifest_key == mk_new
    assert verified.manifest.quad_count == 1
    assert all(body.closed for body in fake.bodies)

    # Missing object surfaces concise 404 TargetError.
    with pytest.raises(TargetError, match="HTTP 404 NoSuchKey"):
        target.get_bytes("cluster/default/nonexistent.nq.zst")


def test_create_target_and_cli_s3_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    s3_cfg = S3TargetConfig(
        bucket="cli-test-bucket",
        region="us-east-1",
        endpoint_url="http://127.0.0.1:5000",
        addressing_style="path",
        sse="AES256",
        access_key_id=SecretRef("direct", "testing"),
        secret_access_key=SecretRef("direct", "testing"),
    )
    created = create_target(s3_cfg)
    assert isinstance(created, S3BackupTarget)
    assert created.bucket == "cli-test-bucket"

    rc = main(
        [
            "data",
            "backup",
            "--target-type",
            "s3",
            "--s3-bucket",
            "cli-test-bucket",
            "--s3-region",
            "eu-central-1",
            "--s3-endpoint",
            "http://127.0.0.1:5000",
            "--s3-addressing-style",
            "path",
            "--s3-sse",
            "AES256",
            "--target-prefix",
            "prod",
            "--tier",
            "weekly",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    assert payload[0]["target_type"] == "s3"
    assert payload[0]["dry_run"] is True
    assert payload[0]["manifest"]["tier"] == "weekly"
    assert payload[0]["payload_key"].startswith("prod/default/")
