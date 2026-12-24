"""Streaming backup and atomic cold-restore DR drill against local filesystem target."""

import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import ADMIN_AUTH, BACKUP_USER_AUTH, RO_USER_AUTH, RW_USER_AUTH
from perfectly_good_fuseki.backup import (
    BackupConfig,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    PipelineConfig,
    RestoreError,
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


@pytest.mark.capability("backup_restore_dr")
def test_streaming_backup_and_atomic_cold_restore_dr_drill(runtime: str, test_image: str, tmp_path: Path) -> None:
    """End-to-end DR drill: backup via backup_user -> mutate/poison -> atomic cold restore -> verify SPARQL + Lucene."""
    suffix = uuid.uuid4().hex[:8]
    cname = f"pgfuseki-it-dr-{suffix}"
    vname = f"pgfuseki-it-dr-data-{suffix}"
    port = find_free_port(DEFAULT_HOST, 3080)
    labels = ephemeral_label_args()
    backup_store = tmp_path / "dr-backups"

    run_cmd([runtime, "volume", "create", *labels, vname], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-p",
                f"{port}:3030",
                "-v",
                f"{vname}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, port, timeout=45.0) is not None

        def _update(sparql: str) -> None:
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

        def _query(sparql: str) -> list[dict[str, Any]]:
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

        # 1. Seed default graph + named graph with Lucene-indexed labels.
        _update(
            """
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
            INSERT DATA {
              <http://example.org/dr/keep1> rdfs:label "pristine quantum ontology" ;
                                            skos:prefLabel "golden dr concept" .
              GRAPH <http://example.org/dr/named> {
                <http://example.org/dr/keep2> rdfs:label "preserved named graph item" .
              }
            }
            """
        )

        # 2. Stream MVCC backup using dedicated least-privilege backup_user -> zstd + dual SHA-256 manifest.
        url = f"http://{DEFAULT_HOST}:{port}"
        cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="http-stream",
                url=url,
                datasets=("default",),
                username=BACKUP_USER_AUTH[0],
                password=SecretRef("direct", BACKUP_USER_AUTH[1]),
                admin_username=ADMIN_AUTH[0],
                admin_password=SecretRef("direct", ADMIN_AUTH[1]),
                data_volume=vname,
                image=test_image,
            ),
            pipeline=PipelineConfig(compression="zstd", compression_level=6),
            target=FilesystemTargetConfig(path=backup_store, prefix="dr-drill"),
            log_format="json",
        )
        results = run_backup(cfg, explicit_tier="weekly")
        assert len(results) == 1
        manifest = results[0].manifest
        assert manifest.tier == "weekly"
        assert manifest.compression == "zstd"
        assert manifest.quad_count == 3
        assert manifest.fuseki_version != "unknown"
        assert (
            verify_backup(cfg, manifest_key=results[0].manifest_key).stats.plaintext_bytes == manifest.plaintext_bytes
        )

        # 2b. Verify admin-api backup mode also streams through the exact same pipeline.
        admin_cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="admin-api",
                url=url,
                datasets=("default",),
                admin_username=ADMIN_AUTH[0],
                admin_password=SecretRef("direct", ADMIN_AUTH[1]),
                data_volume=vname,
                image=test_image,
            ),
            pipeline=PipelineConfig(compression="zstd", compression_level=6),
            target=FilesystemTargetConfig(path=backup_store, prefix="admin-api-check"),
        )
        admin_res = run_backup(admin_cfg, runtime=runtime, image=test_image)
        assert admin_res[0].manifest.quad_count == 3
        assert verify_backup(admin_cfg, manifest_key=admin_res[0].manifest_key).manifest.source_mode == "admin-api"

        # 3. Simulate disaster: delete pristine data and insert poisoned triples (including Lucene-indexed).
        _update(
            """
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            DELETE WHERE { <http://example.org/dr/keep1> ?p ?o } ;
            DELETE WHERE { GRAPH <http://example.org/dr/named> { ?s ?p ?o } } ;
            INSERT DATA {
              <http://example.org/dr/poison> rdfs:label "ransomware poisoned quantum triple" .
            }
            """
        )
        poison_hits = _query(
            'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE { ?s text:query "ransomware" }'
        )
        assert len(poison_hits) == 1

        # 3b. Exclusivity guard (#176): omitting container_name while `cname` is running must fail closed!
        with pytest.raises(RestoreError, match="currently mounted by running container"):
            run_restore(
                cfg,
                manifest_key=results[0].manifest_key,
                mode="cold",
                data_volume=vname,
                container_name=None,
                image=test_image,
                runtime=runtime,
            )

        # 4. Atomic cold restore (stops container -> tdb2.tdbloader -> jena.textindexer -> atomic swap -> restarts).
        restored = run_restore(
            cfg,
            manifest_key=results[0].manifest_key,
            mode="cold",
            data_volume=vname,
            container_name=cname,
            image=test_image,
            runtime=runtime,
        )
        assert restored.mode == "cold"
        assert restored.lucene_rebuilt is True
        assert wait_for_healthy(DEFAULT_HOST, port, timeout=45.0) is not None

        # 5. Verify SPARQL default + named graph AND Lucene fulltext match pre-disaster state with ZERO stale hits!
        default_rows = _query(
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?s ?l WHERE { ?s rdfs:label ?l }"
        )
        assert [(r["s"]["value"], r["l"]["value"]) for r in default_rows] == [
            ("http://example.org/dr/keep1", "pristine quantum ontology")
        ]

        named_rows = _query(
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            "SELECT ?s ?l WHERE { GRAPH <http://example.org/dr/named> { ?s rdfs:label ?l } }"
        )
        assert [(r["s"]["value"], r["l"]["value"]) for r in named_rows] == [
            ("http://example.org/dr/keep2", "preserved named graph item")
        ]

        lucene_good = _query('PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE { ?s text:query "quantum" }')
        assert [r["s"]["value"] for r in lucene_good] == ["http://example.org/dr/keep1"]

        lucene_poison = _query(
            'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE { ?s text:query "ransomware" }'
        )
        assert lucene_poison == []

        # 6. Verify offline-tdb2 source streams cleanly when container is stopped.
        run_cmd([runtime, "stop", cname], capture=True)
        offline_cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="offline-tdb2",
                datasets=("default",),
                data_volume=vname,
                image=test_image,
            ),
            pipeline=PipelineConfig(compression="zstd", compression_level=3),
            target=FilesystemTargetConfig(path=backup_store, prefix="offline-check"),
        )
        offline_res = run_backup(offline_cfg, runtime=runtime, image=test_image)
        assert offline_res[0].manifest.quad_count == 3
        assert len(list_backups(offline_cfg, dataset="default")) == 1
        assert (
            verify_backup(offline_cfg, manifest_key=offline_res[0].manifest_key).manifest.source_mode == "offline-tdb2"
        )
    finally:
        teardown_ephemeral(runtime, container=cname, volume=vname)
