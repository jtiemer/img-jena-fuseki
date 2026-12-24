"""Offline unit tests for Azure Blob / ADLS Gen2 target config, streaming, WORM immutability, and lifecycle (#34)."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dep_check import check_azurite_version_warning, resolve_azurite_image_ref
from perfectly_good_fuseki.backup import (
    MANIFEST_SCHEMA_VERSION,
    AzureBlobBackupTarget,
    AzureBlobTargetConfig,
    BackupConfig,
    BackupConfigError,
    BackupManifest,
    PutObjectMetadata,
    RetentionConfig,
    RetentionTier,
    SecretRef,
    TargetError,
    create_target,
    generate_azure_lifecycle_policy,
    list_backups,
    load_backup_config,
    prune_backups,
    verify_backup,
)
from perfectly_good_fuseki.backup.pipeline import StreamingBackupEncoder
from perfectly_good_fuseki.cli import main


class _FakeAzureError(RuntimeError):
    def __init__(self, status_code: int, error_code: str, reason: str) -> None:
        super().__init__(f"{error_code}: {reason}")
        self.status_code = status_code
        self.error_code = error_code
        self.reason = reason


@dataclass
class _FakeBlobItem:
    name: str


class _FakeDownloader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closed = False

    def chunks(self):
        step = 4096
        for i in range(0, len(self._data), step):
            yield self._data[i : i + step]

    def close(self) -> None:
        self.closed = True


class _FakeBlobClient:
    def __init__(self, parent: _FakeContainerClient, key: str) -> None:
        self._parent = parent
        self._key = key

    def upload_blob(self, data: bytes, *, overwrite: bool = False, **kwargs: Any) -> dict[str, Any]:
        self._parent.calls.append(("upload_blob", {"key": self._key, "overwrite": overwrite, **kwargs}))
        if not overwrite and self._key in self._parent.blobs:
            raise _FakeAzureError(409, "BlobAlreadyExists", "The specified blob already exists.")
        self._parent.blobs[self._key] = bytes(data)
        self._parent.blob_meta[self._key] = dict(kwargs)
        return {}

    def stage_block(self, *, block_id: str, data: bytes, **kwargs: Any) -> None:
        self._parent.calls.append(("stage_block", {"key": self._key, "block_id": block_id, "len": len(data), **kwargs}))
        self._parent.staged.setdefault(self._key, {})[block_id] = bytes(data)

    def commit_block_list(self, block_list: list[str], **kwargs: Any) -> dict[str, Any]:
        self._parent.calls.append(("commit_block_list", {"key": self._key, "blocks": list(block_list), **kwargs}))
        if kwargs.get("if_none_match") == "*" and self._key in self._parent.blobs:
            raise _FakeAzureError(409, "BlobAlreadyExists", "The specified blob already exists.")
        staged = self._parent.staged.pop(self._key, {})
        self._parent.blobs[self._key] = b"".join(staged[bid] for bid in block_list)
        self._parent.blob_meta[self._key] = dict(kwargs)
        return {}

    def download_blob(self, **kwargs: Any) -> _FakeDownloader:
        if self._parent.write_only:
            raise AssertionError("write-only backup path must NEVER call download_blob")
        self._parent.calls.append(("download_blob", {"key": self._key, **kwargs}))
        if self._key not in self._parent.blobs:
            raise _FakeAzureError(404, "BlobNotFound", "The specified blob does not exist.")
        dl = _FakeDownloader(self._parent.blobs[self._key])
        self._parent.downloaders.append(dl)
        return dl

    def delete_blob(self, **kwargs: Any) -> None:
        raise AssertionError(f"AzureBlobBackupTarget must NEVER call delete_blob: {kwargs}")


class _FakeContainerClient:
    def __init__(self, *, write_only: bool = False) -> None:
        self.write_only = write_only
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.blobs: dict[str, bytes] = {}
        self.blob_meta: dict[str, dict[str, Any]] = {}
        self.staged: dict[str, dict[str, bytes]] = {}
        self.downloaders: list[_FakeDownloader] = []

    def get_blob_client(self, key: str) -> _FakeBlobClient:
        return _FakeBlobClient(self, key)

    def list_blobs(self, *, name_starts_with: str | None = None) -> list[_FakeBlobItem]:
        if self.write_only:
            raise AssertionError("write-only backup path must NEVER call list_blobs")
        self.calls.append(("list_blobs", {"name_starts_with": name_starts_with}))
        prefix = name_starts_with or ""
        return [_FakeBlobItem(name=k) for k in sorted(self.blobs) if k.startswith(prefix)]


# ── Configuration, Env Fallback (`AZURE_STORAGE_*`) & Fail-Closed Validation ─


def test_azure_config_loads_toml_yaml_env_and_cli_precedence(tmp_path: Path) -> None:
    key_file = tmp_path / "az.key"
    key_file.write_text("file-az-key\n", encoding="utf-8")

    toml_cfg = tmp_path / "azure.toml"
    toml_cfg.write_text(
        f"""
[target]
type = "azure-blob"
container = "fuseki-dr-backups"
prefix = "prod/eu"
account_name = "myfusekistorage"
account_key = "file://{key_file}"
block_size_mb = 8
access_tier = "Cool"
encryption_scope = "cmk-fuseki-scope"
verify_tls = false
""",
        encoding="utf-8",
    )

    cfg = load_backup_config(config_path=toml_cfg, env={})
    assert isinstance(cfg.target, AzureBlobTargetConfig)
    assert cfg.target.container == "fuseki-dr-backups"
    assert cfg.target.prefix == "prod/eu"
    assert cfg.target.account_name == "myfusekistorage"
    assert cfg.target.block_size_mb == 8
    assert cfg.target.access_tier == "Cool"
    assert cfg.target.encryption_scope == "cmk-fuseki-scope"
    assert cfg.target.verify_tls is False
    assert cfg.target.account_key is not None
    assert cfg.target.account_key.resolve().get_secret_value() == "file-az-key"

    # Standard AZURE_STORAGE_ACCOUNT & AZURE_STORAGE_KEY env vars work automatically.
    env_cfg = load_backup_config(
        env={
            "PGFUSEKI_BACKUP_AZURE_CONTAINER": "env-container",
            "AZURE_STORAGE_ACCOUNT": "stdacct123",
            "AZURE_STORAGE_KEY": "std-env-key",
        }
    )
    assert isinstance(env_cfg.target, AzureBlobTargetConfig)
    assert env_cfg.target.container == "env-container"
    assert env_cfg.target.account_name == "stdacct123"
    assert env_cfg.target.account_key is not None
    assert env_cfg.target.account_key.resolve().get_secret_value() == "std-env-key"


def test_azure_config_fail_closed_validation(tmp_path: Path) -> None:
    # Plaintext account_key / sas_token in config file rejected.
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text(
        '[target]\ntype = "azure-blob"\ncontainer = "backups"\naccount_name = "acct123"\naccount_key = "raw-key"\n',
        encoding="utf-8",
    )
    with pytest.raises(BackupConfigError, match="plaintext secrets in config files are rejected"):
        load_backup_config(config_path=bad_toml, env={})

    with pytest.raises(BackupConfigError, match="invalid target.container"):
        AzureBlobTargetConfig(container="UPPER_BAD", account_name="acct123")
    with pytest.raises(BackupConfigError, match="invalid target.container"):
        AzureBlobTargetConfig(container="double--hyphen", account_name="acct123")
    with pytest.raises(BackupConfigError, match="requires target.account_name, target.account_url"):
        AzureBlobTargetConfig(container="valid-container")
    with pytest.raises(BackupConfigError, match="mutually exclusive"):
        AzureBlobTargetConfig(
            container="valid-container",
            account_name="acct123",
            account_key=SecretRef("env", "K1"),
            sas_token=SecretRef("env", "S1"),
        )
    with pytest.raises(BackupConfigError, match="mutually exclusive"):
        AzureBlobTargetConfig(
            container="valid-container",
            connection_string=SecretRef("env", "C1"),
            account_key=SecretRef("env", "K1"),
        )
    with pytest.raises(BackupConfigError, match="must be >= 1"):
        AzureBlobTargetConfig(container="valid-container", account_name="acct123", block_size_mb=0)


# ── Write-Only Posture, Immutability, Tags, Access Tiers & Block Streaming ──


def test_azure_target_write_only_immutability_tags_tier_and_overwrite_guard() -> None:
    fake = _FakeContainerClient(write_only=True)
    cfg = AzureBlobTargetConfig(
        container="worm-container",
        prefix="prod",
        account_name="myfusekistorage",
        encryption_scope="cmk-scope",
    )
    target = AzureBlobBackupTarget(cfg, container_client=fake)
    assert not hasattr(target, "delete")
    assert not hasattr(target, "delete_object")
    assert target.target_type == "azure-blob"

    retain_until = datetime(2027, 1, 15, 0, 0, 0, tzinfo=UTC)
    meta = PutObjectMetadata(
        content_type="application/zstd",
        tier="monthly",
        dataset="default",
        retain_until=retain_until,
        lock_mode="COMPLIANCE",
        storage_class="STANDARD_IA",
        extra_tags={"env": "prod"},
    )
    written = target.put_stream("prod/default/2026/12/22/snap.nq.zst", [b"hello ", b"azure"], meta)
    assert written == 11
    assert [op for op, _ in fake.calls] == ["upload_blob"]
    kw = fake.calls[0][1]
    assert kw["overwrite"] is False
    assert kw["standard_blob_tier"] == "Cool"
    assert kw["encryption_scope"] == "cmk-scope"
    assert kw["tags"] == {"tier": "monthly", "dataset": "default", "env": "prod"}
    assert kw["metadata"] == {"tier": "monthly", "dataset": "default", "env": "prod"}
    assert kw["immutability_policy"].policy_mode == "Locked"
    assert kw["immutability_policy"].expiry_time == retain_until

    # Overwriting an existing key fails closed with 409 BlobAlreadyExists.
    with pytest.raises(TargetError, match="HTTP 409 BlobAlreadyExists"):
        target.put_bytes("prod/default/2026/12/22/snap.nq.zst", b"overwrite-attempt", meta)

    # GOVERNANCE maps to Azure Unlocked immutability; NONE omits immutability_policy.
    gov_meta = PutObjectMetadata(
        content_type="application/json",
        tier="daily",
        dataset="default",
        retain_until=retain_until,
        lock_mode="GOVERNANCE",
        storage_class="GLACIER_IR",
    )
    target.put_bytes("prod/default/2026/12/22/gov.json", b"{}", gov_meta)
    assert fake.calls[-1][1]["immutability_policy"].policy_mode == "Unlocked"
    assert fake.calls[-1][1]["standard_blob_tier"] == "Cold"

    # Client-side prune fails closed on Azure Blob targets (directs operator to lifecycle policy).
    with pytest.raises(TargetError, match="client-side prune is not supported"):
        prune_backups(BackupConfig(target=cfg), target=target)


def test_azure_target_streaming_block_blob_staging_and_commit() -> None:
    fake = _FakeContainerClient(write_only=True)
    cfg = AzureBlobTargetConfig(container="stream-container", account_name="acct123", block_size_mb=1)
    target = AzureBlobBackupTarget(cfg, container_client=fake)

    half_mib = b"B" * (512 * 1024)
    retain_until = datetime.now(UTC) + timedelta(days=7)
    meta = PutObjectMetadata(
        content_type="application/zstd",
        tier="weekly",
        dataset="default",
        retain_until=retain_until,
        lock_mode="COMPLIANCE",
        storage_class="STANDARD",
    )

    # 2.5 MiB across 5 chunks with 1 MiB block size -> 3 blocks (1 MiB, 1 MiB, 0.5 MiB) + commit_block_list.
    total = target.put_stream("default/2026/12/22/big.nq.zst", [half_mib] * 5, meta)
    assert total == 5 * len(half_mib)
    assert [op for op, _ in fake.calls] == ["stage_block", "stage_block", "stage_block", "commit_block_list"]
    commit_kw = fake.calls[-1][1]
    assert commit_kw["if_none_match"] == "*"
    assert commit_kw["immutability_policy"].policy_mode == "Locked"
    assert commit_kw["standard_blob_tier"] == "Hot"
    assert fake.blobs["default/2026/12/22/big.nq.zst"] == half_mib * 5

    # Per-upload random block IDs (#180): fixed base64 length and strictly disjoint across uploads.
    first_block_ids = commit_kw["blocks"]
    assert len({len(bid) for bid in first_block_ids}) == 1
    fake.calls.clear()
    total2 = target.put_stream("default/2026/12/22/big2.nq.zst", [half_mib] * 5, meta)
    assert total2 == 5 * len(half_mib)
    second_block_ids = fake.calls[-1][1]["blocks"]
    assert len({len(bid) for bid in second_block_ids}) == 1
    assert set(first_block_ids).isdisjoint(set(second_block_ids))


def test_azure_list_verify_lifecycle_policy_cli_and_azurite_dep_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeContainerClient(write_only=False)
    az_cfg = AzureBlobTargetConfig(container="dr-container", prefix="cluster", account_name="acct123")
    target = AzureBlobBackupTarget(az_cfg, container_client=fake)
    backup_cfg = BackupConfig(target=az_cfg)

    enc = StreamingBackupEncoder(backup_cfg.pipeline)
    nquads = b'<http://ex/1> <http://ex/p> "azure" .\n'
    payload = b"".join(enc.encode([nquads]))
    stats = enc.stats
    pkey = "cluster/default/2026/12/22/default_node1_20261222T010000Z_daily.nq.zst"
    mkey = f"{pkey}.manifest.json"
    target.put_bytes(pkey, payload, PutObjectMetadata(content_type="application/zstd", tier="daily", dataset="default"))
    manifest = BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        dataset="default",
        created_at="2026-12-22T01:00:00Z",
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
        retain_until="2026-12-29T01:00:00Z",
        payload_key=pkey,
    )
    target.put_bytes(
        mkey,
        manifest.to_json_bytes(),
        PutObjectMetadata(content_type="application/json", tier="daily", dataset="default"),
    )

    entries = list_backups(backup_cfg, target=target, dataset="default")
    assert [e.manifest_key for e in entries] == [mkey]
    verified = verify_backup(backup_cfg, target=target, manifest_key=mkey)
    assert verified.stats.plaintext_bytes == len(nquads)
    assert all(dl.closed for dl in fake.downloaders)

    # Azure Lifecycle Management Policy JSON generation (direct + CLI --provider azure).
    retention = RetentionConfig(
        tiers=(
            RetentionTier(name="yearly", match="month_day=01-01", retain_days=365, lock_mode="COMPLIANCE"),
            RetentionTier(name="daily", match="always", retain_days=7, lock_mode="NONE"),
        )
    )
    az_policy = generate_azure_lifecycle_policy(retention, container="dr-container", prefix="cluster")
    assert len(az_policy["rules"]) == 2
    assert az_policy["rules"][0]["definition"]["filters"]["prefixMatch"] == ["dr-container/cluster/"]
    assert az_policy["rules"][0]["definition"]["filters"]["blobIndexMatch"] == [
        {"name": "tier", "op": "==", "value": "yearly"}
    ]
    base_del = az_policy["rules"][0]["definition"]["actions"]["baseBlob"]["delete"]
    assert base_del["daysAfterModificationGreaterThan"] == 366

    rc_lc = main(
        ["data", "lifecycle-policy", "--provider", "azure", "--azure-container", "my-az", "--target-prefix", "p"]
    )
    assert rc_lc == 0
    parsed_cli = json.loads(capsys.readouterr().out)
    assert parsed_cli["rules"][0]["definition"]["filters"]["prefixMatch"] == ["my-az/p/"]

    # create_target + CLI dry-run with --target-type azure-blob.
    created = create_target(
        AzureBlobTargetConfig(
            container="dr-container",
            account_url="http://127.0.0.1:10000/devstoreaccount1",
            account_key=SecretRef("direct", "fakekey"),
        )
    )
    assert isinstance(created, AzureBlobBackupTarget)

    rc_dry = main(
        [
            "data",
            "backup",
            "--target-type",
            "azure-blob",
            "--azure-container",
            "dr-container",
            "--azure-account-name",
            "devstoreaccount1",
            "--azure-account-url",
            "http://127.0.0.1:10000/devstoreaccount1",
            "--dry-run",
            "--json",
        ]
    )
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out[0]["target_type"] == "azure-blob"

    # Azurite dep_check resolution and version warnings.
    (tmp_path / "ci-tools.env").write_text("AZURITE_VERSION=3.38.0\n", encoding="utf-8")
    ref, pinned = resolve_azurite_image_ref(tmp_path, env={})
    assert ref == "mcr.microsoft.com/azure-storage/azurite:3.38.0"
    assert pinned == "3.38.0"
    assert check_azurite_version_warning("3.38.0", pinned_version="3.38.0") is None
    assert "older than pinned 3.38.0" in (check_azurite_version_warning("3.35.0", pinned_version="3.38.0") or "")
    assert "below minimum supported 3.30.0" in (check_azurite_version_warning("3.20.0", pinned_version="3.38.0") or "")
