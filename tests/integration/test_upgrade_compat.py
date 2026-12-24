"""Persistent-volume upgrade compatibility test from the previous released pgfuseki image (#187)."""

import os
import uuid
from pathlib import Path

import pytest

from dep_check import resolve_previous_release_image
from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import (
    ADMIN_AUTH,
    BACKUP_USER_AUTH,
    RO_USER_AUTH,
    RW_USER_AUTH,
    sparql_query,
    sparql_update,
)
from perfectly_good_fuseki.backup import (
    BackupConfig,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    SecretRef,
    run_backup,
    verify_backup,
)
from perfectly_good_fuseki.common import DEFAULT_HOST, find_repo_root, run_cmd
from perfectly_good_fuseki.container import find_free_port, image_exists
from perfectly_good_fuseki.http_client import http_request, wait_for_healthy

ROOT_DIR = find_repo_root()
pytestmark = [pytest.mark.integration, pytest.mark.upgrade]


def _resolve_upgrade_source_image(runtime: str) -> str:
    explicit_ref = os.environ.get("PGFUSEKI_UPGRADE_FROM_IMAGE", "").strip()
    force_run = os.environ.get("PGFUSEKI_RUN_UPGRADE_TEST", "").strip().lower() in {"1", "true", "yes"}
    prev_ref, _ = resolve_previous_release_image(ROOT_DIR)
    if not prev_ref:
        if force_run:
            pytest.fail("PGFUSEKI_RUN_UPGRADE_TEST=true but no previous release tag or override was found")
        pytest.skip("No previous release tag found; set PGFUSEKI_UPGRADE_FROM_IMAGE=<ref> to run upgrade test")

    if not image_exists(prev_ref, runtime=runtime):
        if explicit_ref or force_run:
            pull = run_cmd([runtime, "pull", prev_ref], check=False, capture=True)
            if pull.returncode != 0:
                pytest.fail(f"Failed to pull previous release image {prev_ref!r}:\n{pull.stdout}\n{pull.stderr}")
        else:
            pytest.skip(
                f"Previous release image {prev_ref!r} is not cached locally "
                "(set PGFUSEKI_RUN_UPGRADE_TEST=true or PGFUSEKI_UPGRADE_FROM_IMAGE=<ref> to pull and run)"
            )
    return prev_ref


def test_persistent_volume_upgrade_from_previous_release(
    runtime: str,
    test_image: str,
    tmp_path: Path,
) -> None:
    """Seed TDB2 + Lucene with previous release, upgrade container in place, verify data, Lucene, RBAC & backup."""
    from conftest import FusekiInstance

    prev_image = _resolve_upgrade_source_image(runtime)
    suffix = uuid.uuid4().hex[:8]
    volume = f"pgfuseki-upg-data-{suffix}"
    old_ctr = f"pgfuseki-upg-old-{suffix}"
    new_ctr = f"pgfuseki-upg-new-{suffix}"
    labels = ephemeral_label_args()

    run_cmd([runtime, "volume", "create", *labels, volume], capture=True)
    try:
        # 1. Start the previous released image with its own shipped config against the persistent volume.
        old_port = find_free_port(DEFAULT_HOST, 3030)
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                old_ctr,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-p",
                f"{old_port}:3030",
                "-e",
                "REQUIRE_LUCENE=true",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-v",
                f"{volume}:/fuseki/data",
                prev_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, old_port, timeout=60.0) is not None
        old_inst = FusekiInstance(
            runtime=runtime,
            container=old_ctr,
            volume=volume,
            host=DEFAULT_HOST,
            port=old_port,
            image=prev_image,
        )

        # Seed default + named graphs and Lucene-indexed labels on the previous release.
        seed = sparql_update(
            old_inst,
            """
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
            INSERT DATA {
              <http://example.org/upgrade/item1> rdfs:label "preupgradepersistentlabel" ;
                                                 skos:prefLabel "preupgradeprefconcept" ;
                                                 rdfs:comment "preupgradecommenttext" .
              GRAPH <http://example.org/upgrade/named> {
                <http://example.org/upgrade/item2> rdfs:label "preupgradenameditem" .
              }
            }
            """,
        )
        assert seed.status in {200, 204}, f"seed on {prev_image} failed: {seed.status} {seed.body}"

        pre_lucene = sparql_query(
            old_inst,
            """
            PREFIX text: <http://jena.apache.org/text#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "preupgradepersistentlabel") . }
            """,
        )
        assert pre_lucene.status == 200
        assert len(pre_lucene.json()["results"]["bindings"]) == 1

        # Cleanly stop & remove the old container while preserving the named volume.
        teardown_ephemeral(runtime, container=old_ctr)

        # 2. Start the current test image against the EXACT same persistent volume.
        new_port = find_free_port(DEFAULT_HOST, 3030)
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                new_ctr,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-p",
                f"{new_port}:3030",
                "-e",
                "REQUIRE_LUCENE=true",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-v",
                f"{volume}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        stamp = wait_for_healthy(DEFAULT_HOST, new_port, timeout=60.0)
        if stamp is None:
            logs = run_cmd([runtime, "logs", new_ctr], capture=True, check=False)
            pytest.fail(f"Upgraded container '{new_ctr}' failed health check:\n{logs.stdout}\n{logs.stderr}")
        new_inst = FusekiInstance(
            runtime=runtime,
            container=new_ctr,
            volume=volume,
            host=DEFAULT_HOST,
            port=new_port,
            image=test_image,
        )

        # 3. Verify pre-upgrade default & named graph data survived intact.
        def_q = sparql_query(
            new_inst,
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            "SELECT ?l WHERE { <http://example.org/upgrade/item1> rdfs:label ?l }",
        )
        assert def_q.status == 200
        assert [b["l"]["value"] for b in def_q.json()["results"]["bindings"]] == ["preupgradepersistentlabel"]

        named_q = sparql_query(
            new_inst,
            "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            "SELECT ?l WHERE { GRAPH <http://example.org/upgrade/named> { ?s rdfs:label ?l } }",
        )
        assert named_q.status == 200
        assert [b["l"]["value"] for b in named_q.json()["results"]["bindings"]] == ["preupgradenameditem"]

        # 4. Verify pre-upgrade Lucene fulltext index remains searchable after upgrade.
        post_lucene = sparql_query(
            new_inst,
            """
            PREFIX text: <http://jena.apache.org/text#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "preupgradepersistentlabel") . }
            """,
        )
        assert post_lucene.status == 200
        assert len(post_lucene.json()["results"]["bindings"]) == 1

        # 5. Verify post-upgrade writes & Lucene indexing work seamlessly on the upgraded store.
        post_write = sparql_update(
            new_inst,
            """
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            INSERT DATA { <http://example.org/upgrade/item3> rdfs:label "postupgradefreshlabel" . }
            """,
        )
        assert post_write.status in {200, 204}
        fresh_lucene = sparql_query(
            new_inst,
            """
            PREFIX text: <http://jena.apache.org/text#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "postupgradefreshlabel") . }
            """,
        )
        assert fresh_lucene.status == 200
        assert len(fresh_lucene.json()["results"]["bindings"]) == 1

        # 6. Verify Shiro RBAC continuity across roles.
        anon = http_request(DEFAULT_HOST, new_port, "GET", "/default/get", headers={"Accept": "application/n-quads"})
        assert anon is not None and anon.status == 401
        ro_upd = http_request(
            DEFAULT_HOST,
            new_port,
            "POST",
            "/default/update",
            body="INSERT DATA { <http://example.org/no> <http://example.org/p> 'no' }",
            headers={"Content-Type": "application/sparql-update"},
            auth=RO_USER_AUTH,
        )
        assert ro_upd is not None and ro_upd.status == 403
        rw_q = sparql_query(new_inst, "ASK { ?s ?p ?o }", auth=RW_USER_AUTH)
        assert rw_q.status == 200 and rw_q.json()["boolean"] is True
        adm = http_request(DEFAULT_HOST, new_port, "GET", "/$/server", auth=ADMIN_AUTH)
        assert adm is not None and adm.status == 200

        # 7. Verify streaming backup + verification succeeds against the upgraded container.
        bk_dir = tmp_path / "upgrade-backups"
        bk_cfg = BackupConfig(
            source=FusekiSourceConfig(
                url=f"http://{DEFAULT_HOST}:{new_port}",
                username=BACKUP_USER_AUTH[0],
                password=SecretRef("direct", BACKUP_USER_AUTH[1]),
            ),
            target=FilesystemTargetConfig(path=bk_dir),
        )
        bk_results = run_backup(bk_cfg, datasets=["default"])
        assert len(bk_results) == 1
        assert bk_results[0].manifest.quad_count == 5  # 3 default pre + 1 named pre + 1 post-upgrade
        verified = verify_backup(bk_cfg, manifest_key=bk_results[0].manifest_key)
        assert verified.stats.plaintext_bytes == bk_results[0].manifest.plaintext_bytes
    finally:
        teardown_ephemeral(runtime, container=old_ctr)
        teardown_ephemeral(runtime, container=new_ctr, volume=volume)
