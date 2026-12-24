"""AWS S3 WORM and client-side KMS AEAD backup/restore DR drills against Moto."""

import time
import urllib.parse
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import BACKUP_USER_AUTH, MOTO_TEST_CREDS, RO_USER_AUTH, RW_USER_AUTH
from perfectly_good_fuseki.backup import (
    BackupConfig,
    FusekiSourceConfig,
    PipelineConfig,
    PutObjectMetadata,
    RetentionConfig,
    RetentionTier,
    S3BackupTarget,
    S3TargetConfig,
    SecretRef,
    list_backups,
    run_backup,
    run_restore,
    verify_backup,
)
from perfectly_good_fuseki.common import DEFAULT_HOST, run_cmd
from perfectly_good_fuseki.container import find_free_port
from perfectly_good_fuseki.http_client import http_request, wait_for_healthy

pytestmark = pytest.mark.integration


@pytest.mark.capability("s3_worm_backup_dr")
def test_s3_worm_backup_and_cold_restore_dr_drill(runtime: str, test_image: str, moto_image: str) -> None:
    """End-to-end S3 WORM DR drill against motoserver/moto: lock + 403 DELETE proof + fresh container cold restore."""
    import boto3
    from botocore.config import Config as BotocoreConfig
    from botocore.exceptions import ClientError

    suffix = uuid.uuid4().hex[:8]
    moto_cname = f"pgfuseki-it-moto-{suffix}"
    src_cname = f"pgfuseki-it-s3src-{suffix}"
    src_vname = f"pgfuseki-it-s3src-data-{suffix}"
    dr_cname = f"pgfuseki-it-s3dr-{suffix}"
    dr_vname = f"pgfuseki-it-s3dr-data-{suffix}"
    moto_port = find_free_port(DEFAULT_HOST, 5100)
    src_port = find_free_port(DEFAULT_HOST, 3090)
    dr_port = find_free_port(DEFAULT_HOST, src_port + 1)
    labels = ephemeral_label_args()
    bucket = f"pgfuseki-worm-dr-{suffix}"

    run_cmd([runtime, "volume", "create", *labels, src_vname], capture=True)
    run_cmd([runtime, "volume", "create", *labels, dr_vname], capture=True)
    try:
        # 1. Start ephemeral Moto S3 server and source Fuseki container.
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                moto_cname,
                *labels,
                "-p",
                f"{moto_port}:5000",
                moto_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                src_cname,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-p",
                f"{src_port}:3030",
                "-v",
                f"{src_vname}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )

        # Wait for Moto HTTP readiness and Fuseki health.
        deadline = time.monotonic() + 45.0
        moto_ready = False
        while time.monotonic() < deadline:
            if http_request(DEFAULT_HOST, moto_port, "GET", "/moto-api/", timeout=2.0) is not None:
                moto_ready = True
                break
            time.sleep(0.3)
        assert moto_ready, f"Moto container {moto_cname} did not become ready on port {moto_port}"
        assert wait_for_healthy(DEFAULT_HOST, src_port, timeout=45.0) is not None

        moto_url = f"http://{DEFAULT_HOST}:{moto_port}"
        s3_admin = boto3.client(
            "s3",
            endpoint_url=moto_url,
            region_name="us-east-1",
            aws_access_key_id=MOTO_TEST_CREDS[0],
            aws_secret_access_key=MOTO_TEST_CREDS[1],
            config=BotocoreConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        s3_admin.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)

        def _update(port: int, sparql: str) -> None:
            resp = http_request(
                DEFAULT_HOST,
                port,
                "POST",
                "/default/update",
                body=urllib.parse.urlencode({"update": sparql}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                auth=RW_USER_AUTH,
            )
            assert resp is not None and resp.status in {200, 204}

        def _query(port: int, sparql: str) -> list[dict[str, Any]]:
            qs = urllib.parse.urlencode({"query": sparql})
            resp = http_request(
                DEFAULT_HOST,
                port,
                "GET",
                f"/default/query?{qs}",
                headers={"Accept": "application/sparql-results+json"},
                auth=RO_USER_AUTH,
            )
            assert resp is not None and resp.status == 200
            return resp.json()["results"]["bindings"]

        # 2. Seed source Fuseki default + named graphs with Lucene-indexed terms.
        _update(
            src_port,
            """
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
            INSERT DATA {
              <http://example.org/s3dr/item1> rdfs:label "immutable worm archive concept" ;
                                              skos:prefLabel "ransomware proof ontology" .
              GRAPH <http://example.org/s3dr/graph> {
                <http://example.org/s3dr/item2> rdfs:label "named graph s3 backup triple" .
              }
            }
            """,
        )

        # 3. Stream backup + manifest to Moto S3 with Object Lock COMPLIANCE, GFS tags, StorageClass, and SSE.
        s3_target_cfg = S3TargetConfig(
            bucket=bucket,
            region="us-east-1",
            prefix="prod-worm",
            endpoint_url=moto_url,
            addressing_style="path",
            sse="AES256",
            access_key_id=SecretRef("direct", MOTO_TEST_CREDS[0]),
            secret_access_key=SecretRef("direct", MOTO_TEST_CREDS[1]),
            multipart_chunk_size_mb=5,
        )
        cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="http-stream",
                url=f"http://{DEFAULT_HOST}:{src_port}",
                datasets=("default",),
                username=BACKUP_USER_AUTH[0],
                password=SecretRef("direct", BACKUP_USER_AUTH[1]),
            ),
            pipeline=PipelineConfig(compression="zstd", compression_level=6),
            retention=RetentionConfig(
                timezone="UTC",
                tiers=(
                    RetentionTier(
                        name="weekly",
                        match="weekday=sun",
                        retain_days=28,
                        keep_count=4,
                        lock_mode="COMPLIANCE",
                        storage_class="STANDARD_IA",
                    ),
                    RetentionTier(
                        name="daily",
                        match="always",
                        retain_days=7,
                        keep_count=7,
                        lock_mode="COMPLIANCE",
                        storage_class="STANDARD",
                    ),
                ),
            ),
            target=s3_target_cfg,
            log_format="json",
        )
        results = run_backup(cfg, explicit_tier="weekly")
        assert len(results) == 1
        res = results[0]
        assert res.target_type == "s3"
        assert res.manifest.tier == "weekly"
        assert res.manifest.lock_mode == "COMPLIANCE"
        assert res.manifest.storage_class == "STANDARD_IA"
        assert res.manifest.quad_count == 3

        # 4. Assert Object Lock COMPLIANCE, RetainUntilDate, StorageClass, SSE, tags, and 403 DELETE protection!
        now_utc = datetime.now(UTC)
        for key in (res.payload_key, res.manifest_key):
            head = s3_admin.head_object(Bucket=bucket, Key=key)
            assert head["ObjectLockMode"] == "COMPLIANCE"
            retain_dt = head["ObjectLockRetainUntilDate"]
            assert retain_dt > now_utc + timedelta(days=27)
            assert head["ServerSideEncryption"] == "AES256"
            assert head["StorageClass"] == "STANDARD_IA"
            version_id = head["VersionId"]
            assert version_id

            tags = {
                item["Key"]: item["Value"] for item in s3_admin.get_object_tagging(Bucket=bucket, Key=key)["TagSet"]
            }
            assert tags == {"tier": "weekly", "dataset": "default"}

            with pytest.raises(ClientError) as exc_info:
                s3_admin.delete_object(Bucket=bucket, Key=key, VersionId=version_id)
            assert exc_info.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
            assert exc_info.value.response["Error"]["Code"] == "AccessDenied"

        # 4b. Verify streaming multipart upload (> 5 MiB) with COMPLIANCE Object Lock against live Moto.
        mp_target = S3BackupTarget(s3_target_cfg)
        mp_key = "prod-worm/multipart-probe/probe.bin"
        mp_chunk = b"Z" * (1024 * 1024)
        mp_total = mp_target.put_stream(
            mp_key,
            [mp_chunk, mp_chunk, mp_chunk, mp_chunk, mp_chunk, b"tail-bytes"],
            PutObjectMetadata(
                content_type="application/octet-stream",
                tier="daily",
                dataset="default",
                retain_until=now_utc + timedelta(days=7),
                lock_mode="COMPLIANCE",
                storage_class="STANDARD",
            ),
        )
        assert mp_total == 5 * 1024 * 1024 + len(b"tail-bytes")
        mp_head = s3_admin.head_object(Bucket=bucket, Key=mp_key)
        assert mp_head["ObjectLockMode"] == "COMPLIANCE"
        assert mp_head["ServerSideEncryption"] == "AES256"
        mp_tags = {
            item["Key"]: item["Value"] for item in s3_admin.get_object_tagging(Bucket=bucket, Key=mp_key)["TagSet"]
        }
        assert mp_tags == {"tier": "daily", "dataset": "default"}
        with pytest.raises(ClientError) as mp_del_exc:
            s3_admin.delete_object(Bucket=bucket, Key=mp_key, VersionId=mp_head["VersionId"])
        assert mp_del_exc.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403

        # 5. List, verify dual SHA-256 directly from Moto S3, and cold-restore into a FRESH volume & container!
        listed = list_backups(cfg, dataset="default")
        assert len(listed) == 1
        assert listed[0].manifest_key == res.manifest_key
        verified = verify_backup(cfg, manifest_key=res.manifest_key)
        assert verified.stats.plaintext_bytes == res.manifest.plaintext_bytes

        restored = run_restore(
            cfg,
            manifest_key=res.manifest_key,
            mode="cold",
            data_volume=dr_vname,
            image=test_image,
            runtime=runtime,
        )
        assert restored.mode == "cold"
        assert restored.lucene_rebuilt is True

        # 6. Boot a brand-new Fuseki container against the restored DR volume -> assert 100% SPARQL + Lucene match!
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                dr_cname,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-p",
                f"{dr_port}:3030",
                "-v",
                f"{dr_vname}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, dr_port, timeout=45.0) is not None

        default_rows = _query(
            dr_port,
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?s ?l WHERE { ?s rdfs:label ?l }",
        )
        assert [(r["s"]["value"], r["l"]["value"]) for r in default_rows] == [
            ("http://example.org/s3dr/item1", "immutable worm archive concept")
        ]
        named_rows = _query(
            dr_port,
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            "SELECT ?s ?l WHERE { GRAPH <http://example.org/s3dr/graph> { ?s rdfs:label ?l } }",
        )
        assert [(r["s"]["value"], r["l"]["value"]) for r in named_rows] == [
            ("http://example.org/s3dr/item2", "named graph s3 backup triple")
        ]
        lucene_hits = _query(
            dr_port,
            'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE { ?s text:query "immutable" }',
        )
        assert [r["s"]["value"] for r in lucene_hits] == ["http://example.org/s3dr/item1"]
    finally:
        teardown_ephemeral(runtime, container=dr_cname, volume=dr_vname)
        teardown_ephemeral(runtime, container=src_cname, volume=src_vname)
        teardown_ephemeral(runtime, container=moto_cname)


@pytest.mark.capability("encrypted_s3_kms_backup_dr")
def test_encrypted_s3_kms_backup_and_cold_restore_dr_drill(runtime: str, test_image: str, moto_image: str) -> None:
    """End-to-end Moto S3+KMS encrypted DR drill: zero plaintext in S3 ciphertext + cold restore into fresh Fuseki."""
    import boto3
    from botocore.config import Config as BotocoreConfig

    suffix = uuid.uuid4().hex[:8]
    moto_cname = f"pgfuseki-it-kmoto-{suffix}"
    src_cname = f"pgfuseki-it-ksrc-{suffix}"
    src_vname = f"pgfuseki-it-ksrc-data-{suffix}"
    dr_cname = f"pgfuseki-it-kdr-{suffix}"
    dr_vname = f"pgfuseki-it-kdr-data-{suffix}"
    moto_port = find_free_port(DEFAULT_HOST, 5200)
    src_port = find_free_port(DEFAULT_HOST, 3110)
    dr_port = find_free_port(DEFAULT_HOST, src_port + 1)
    labels = ephemeral_label_args()
    bucket = f"pgfuseki-kms-dr-{suffix}"

    run_cmd([runtime, "volume", "create", *labels, src_vname], capture=True)
    run_cmd([runtime, "volume", "create", *labels, dr_vname], capture=True)
    try:
        run_cmd(
            [runtime, "run", "-d", "--name", moto_cname, *labels, "-p", f"{moto_port}:5000", moto_image],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                src_cname,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-p",
                f"{src_port}:3030",
                "-v",
                f"{src_vname}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )

        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            if http_request(DEFAULT_HOST, moto_port, "GET", "/moto-api/", timeout=2.0) is not None:
                break
            time.sleep(0.3)
        assert wait_for_healthy(DEFAULT_HOST, src_port, timeout=45.0) is not None

        moto_url = f"http://{DEFAULT_HOST}:{moto_port}"
        s3_admin = boto3.client(
            "s3",
            endpoint_url=moto_url,
            region_name="us-east-1",
            aws_access_key_id=MOTO_TEST_CREDS[0],
            aws_secret_access_key=MOTO_TEST_CREDS[1],
            config=BotocoreConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
        s3_admin.create_bucket(Bucket=bucket)
        kms_admin = boto3.client(
            "kms",
            endpoint_url=moto_url,
            region_name="us-east-1",
            aws_access_key_id=MOTO_TEST_CREDS[0],
            aws_secret_access_key=MOTO_TEST_CREDS[1],
        )
        kms_key_id = kms_admin.create_key(Description="pgfuseki DR test key")["KeyMetadata"]["KeyId"]

        # Seed sensitive RDF triples.
        upd = http_request(
            DEFAULT_HOST,
            src_port,
            "POST",
            "/default/update",
            body=urllib.parse.urlencode(
                {
                    "update": (
                        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
                        "INSERT DATA { <http://example.org/classified/alpha> "
                        'rdfs:label "zero-knowledge-secret-term" . }'
                    )
                }
            ),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=RW_USER_AUTH,
        )
        assert upd is not None and upd.status in {200, 204}

        cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="http-stream",
                url=f"http://{DEFAULT_HOST}:{src_port}",
                datasets=("default",),
                username=BACKUP_USER_AUTH[0],
                password=SecretRef("direct", BACKUP_USER_AUTH[1]),
            ),
            pipeline=PipelineConfig(
                compression="none",
                encryption="aws-kms",
                kms_key_id=kms_key_id,
                kms_region="us-east-1",
                kms_endpoint_url=moto_url,
                kms_access_key_id=SecretRef("direct", MOTO_TEST_CREDS[0]),
                kms_secret_access_key=SecretRef("direct", MOTO_TEST_CREDS[1]),
            ),
            target=S3TargetConfig(
                bucket=bucket,
                region="us-east-1",
                prefix="kms-dr",
                endpoint_url=moto_url,
                addressing_style="path",
                access_key_id=SecretRef("direct", MOTO_TEST_CREDS[0]),
                secret_access_key=SecretRef("direct", MOTO_TEST_CREDS[1]),
            ),
        )
        results = run_backup(cfg)
        assert len(results) == 1
        res = results[0]
        assert res.payload_key.endswith(".nq.enc")
        assert res.manifest.encryption == "aws-kms"
        assert res.manifest.encryption_metadata["algorithm"] == "AWS-KMS-AES-256-GCM-STREAM"

        # Download raw ciphertext from Moto S3 and prove ZERO plaintext RDF strings exist in S3!
        raw_ciphertext = s3_admin.get_object(Bucket=bucket, Key=res.payload_key)["Body"].read()
        assert b"zero-knowledge-secret-term" not in raw_ciphertext
        assert b"example.org/classified" not in raw_ciphertext

        # Verify + cold-restore into fresh volume & container via KMS Decrypt.
        verified = verify_backup(cfg, manifest_key=res.manifest_key)
        assert verified.stats.plaintext_bytes == res.manifest.plaintext_bytes

        restored = run_restore(
            cfg,
            manifest_key=res.manifest_key,
            mode="cold",
            data_volume=dr_vname,
            image=test_image,
            runtime=runtime,
        )
        assert restored.lucene_rebuilt is True

        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                dr_cname,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-p",
                f"{dr_port}:3030",
                "-v",
                f"{dr_vname}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, dr_port, timeout=45.0) is not None

        q_sparql = urllib.parse.urlencode(
            {"query": 'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE { ?s text:query "knowledge" }'}
        )
        resp = http_request(
            DEFAULT_HOST,
            dr_port,
            "GET",
            f"/default/query?{q_sparql}",
            headers={"Accept": "application/sparql-results+json"},
            auth=RO_USER_AUTH,
        )
        assert resp is not None and resp.status == 200
        assert [r["s"]["value"] for r in resp.json()["results"]["bindings"]] == ["http://example.org/classified/alpha"]
    finally:
        teardown_ephemeral(runtime, container=dr_cname, volume=dr_vname)
        teardown_ephemeral(runtime, container=src_cname, volume=src_vname)
        teardown_ephemeral(runtime, container=moto_cname)
