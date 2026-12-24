"""Azure Blob / ADLS Gen2 streaming backup and X25519 AEAD DR drill against Azurite."""

import time
import urllib.parse
import uuid

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import BACKUP_USER_AUTH, RO_USER_AUTH, RW_USER_AUTH
from perfectly_good_fuseki.backup import (
    AzureBlobBackupTarget,
    AzureBlobTargetConfig,
    BackupConfig,
    FusekiSourceConfig,
    PipelineConfig,
    PutObjectMetadata,
    SecretRef,
    TargetError,
    generate_x25519_keypair,
    list_backups,
    run_backup,
    run_restore,
    verify_backup,
)
from perfectly_good_fuseki.common import DEFAULT_HOST, run_cmd
from perfectly_good_fuseki.container import find_free_port
from perfectly_good_fuseki.http_client import http_request, wait_for_healthy

pytestmark = pytest.mark.integration


@pytest.mark.capability("azure_blob_backup_dr")
def test_azure_blob_backup_encrypted_and_cold_restore_dr_drill(
    runtime: str, test_image: str, azurite_image: str
) -> None:
    """End-to-end Azurite DR drill: X25519 AEAD + block streaming + overwrite guard + fresh-container cold restore."""
    from azure.storage.blob import BlobServiceClient

    # Well-known public Azurite emulator key from Microsoft Azurite documentation (not a real credential).
    azurite_account = "devstoreaccount1"
    azurite_key = (
        "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsu"  # gitleaks:allow
        "Fq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="
    )

    suffix = uuid.uuid4().hex[:8]
    az_cname = f"pgfuseki-it-azurite-{suffix}"
    src_cname = f"pgfuseki-it-azsrc-{suffix}"
    src_vname = f"pgfuseki-it-azsrc-data-{suffix}"
    dr_cname = f"pgfuseki-it-azdr-{suffix}"
    dr_vname = f"pgfuseki-it-azdr-data-{suffix}"
    az_port = find_free_port(DEFAULT_HOST, 10100)
    src_port = find_free_port(DEFAULT_HOST, 3130)
    dr_port = find_free_port(DEFAULT_HOST, src_port + 1)
    labels = ephemeral_label_args()
    container_name = f"pgfuseki-dr-{suffix}"

    run_cmd([runtime, "volume", "create", *labels, src_vname], capture=True)
    run_cmd([runtime, "volume", "create", *labels, dr_vname], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                az_cname,
                *labels,
                "-p",
                f"127.0.0.1:{az_port}:10000",
                azurite_image,
                "azurite-blob",
                "--blobHost",
                "0.0.0.0",  # noqa: S104 - container-internal listener published only to host 127.0.0.1
                "--blobPort",
                "10000",
                "--skipApiVersionCheck",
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

        deadline = time.monotonic() + 45.0
        az_ready = False
        while time.monotonic() < deadline:
            if http_request(DEFAULT_HOST, az_port, "GET", f"/{azurite_account}?comp=list", timeout=2.0) is not None:
                az_ready = True
                break
            time.sleep(0.3)
        assert az_ready, f"Azurite container {az_cname} did not become ready on port {az_port}"
        assert wait_for_healthy(DEFAULT_HOST, src_port, timeout=45.0) is not None

        az_url = f"http://{DEFAULT_HOST}:{az_port}/{azurite_account}"
        svc = BlobServiceClient(account_url=az_url, credential=azurite_key)
        cc = svc.create_container(container_name)

        # Seed default + named graphs with Lucene-indexed labels.
        upd = http_request(
            DEFAULT_HOST,
            src_port,
            "POST",
            "/default/update",
            body=urllib.parse.urlencode(
                {
                    "update": (
                        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
                        "INSERT DATA { <http://example.org/azdr/item1> "
                        'rdfs:label "azurite cloud archive concept" . '
                        "GRAPH <http://example.org/azdr/g> { <http://example.org/azdr/item2> "
                        'rdfs:label "azure named" . } }'
                    )
                }
            ),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=RW_USER_AUTH,
        )
        assert upd is not None and upd.status in {200, 204}

        pub_b64, priv_b64 = generate_x25519_keypair()
        az_target_cfg = AzureBlobTargetConfig(
            container=container_name,
            prefix="prod-az",
            account_name=azurite_account,
            account_url=az_url,
            account_key=SecretRef("direct", azurite_key),
            block_size_mb=1,
        )
        backup_cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="http-stream",
                url=f"http://{DEFAULT_HOST}:{src_port}",
                datasets=("default",),
                username=BACKUP_USER_AUTH[0],
                password=SecretRef("direct", BACKUP_USER_AUTH[1]),
                source_host="az-node-01",
            ),
            pipeline=PipelineConfig(
                compression="zstd",
                compression_level=6,
                encryption="x25519",
                x25519_public_key=pub_b64,
            ),
            target=az_target_cfg,
            log_format="json",
        )
        results = run_backup(backup_cfg, explicit_tier="weekly")
        assert len(results) == 1
        res = results[0]
        assert res.target_type == "azure-blob"
        assert res.payload_key.endswith(".nq.zst.enc")
        assert "_az-node-01_" in res.payload_key
        assert res.manifest.quad_count == 2

        # Verify raw ciphertext in Azurite contains zero plaintext AND carries metadata + Blob Index Tags.
        bc = cc.get_blob_client(res.payload_key)
        raw_ct = bc.download_blob().readall()
        assert b"azurite cloud archive concept" not in raw_ct
        assert b"example.org/azdr" not in raw_ct
        props = bc.get_blob_properties()
        assert props.metadata == {"tier": "weekly", "dataset": "default"}
        assert bc.get_blob_tags() == {"tier": "weekly", "dataset": "default"}

        # Append-only guard: attempting to overwrite an existing blob key fails with 409 BlobAlreadyExists.
        az_target = AzureBlobBackupTarget(az_target_cfg)
        with pytest.raises(TargetError, match="HTTP 409"):
            az_target.put_bytes(
                res.payload_key,
                b"tamper",
                PutObjectMetadata(content_type="application/octet-stream", tier="weekly", dataset="default"),
            )

        # Multi-block streaming probe (> 1 MiB block size -> stage_block + commit_block_list).
        block_key = "prod-az/block-probe/stream.bin"
        chunk = b"Q" * (700 * 1024)
        staged_total = az_target.put_stream(
            block_key,
            [chunk, chunk, chunk],
            PutObjectMetadata(content_type="application/octet-stream", tier="daily", dataset="default"),
        )
        assert staged_total == 3 * len(chunk)
        assert cc.get_blob_client(block_key).download_blob().readall() == chunk * 3

        # List, verify dual SHA-256 + X25519 decryption, and cold-restore into fresh Fuseki container!
        restore_cfg = BackupConfig(
            source=backup_cfg.source,
            pipeline=PipelineConfig(
                compression="zstd",
                encryption="x25519",
                x25519_private_key=SecretRef("direct", priv_b64),
            ),
            target=az_target_cfg,
        )
        assert len(list_backups(restore_cfg, dataset="default")) == 1
        verified = verify_backup(restore_cfg, manifest_key=res.manifest_key)
        assert verified.stats.plaintext_bytes == res.manifest.plaintext_bytes

        restored = run_restore(
            restore_cfg,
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

        q_lucene = urllib.parse.urlencode(
            {"query": 'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE { ?s text:query "azurite" }'}
        )
        resp = http_request(
            DEFAULT_HOST,
            dr_port,
            "GET",
            f"/default/query?{q_lucene}",
            headers={"Accept": "application/sparql-results+json"},
            auth=RO_USER_AUTH,
        )
        assert resp is not None and resp.status == 200
        assert [r["s"]["value"] for r in resp.json()["results"]["bindings"]] == ["http://example.org/azdr/item1"]
    finally:
        teardown_ephemeral(runtime, container=dr_cname, volume=dr_vname)
        teardown_ephemeral(runtime, container=src_cname, volume=src_vname)
        teardown_ephemeral(runtime, container=az_cname)
