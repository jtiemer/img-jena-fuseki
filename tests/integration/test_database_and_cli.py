"""Core Fuseki database functionality: health, SPARQL, Lucene, GSP, SHACL, persistence, and Jena CLI."""

import gzip
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from ephemeral import ephemeral_label_args
from integration.helpers import ADMIN_AUTH, sparql_query
from perfectly_good_fuseki.common import run_cmd
from perfectly_good_fuseki.http_client import http_request, ping_fuseki, wait_for_healthy

if TYPE_CHECKING:
    from conftest import FusekiInstance

pytestmark = pytest.mark.integration


@pytest.mark.capability("health_ping")
def test_health_ping_unauthenticated(fuseki_instance: FusekiInstance) -> None:
    stamp = ping_fuseki(fuseki_instance.host, fuseki_instance.port)
    assert stamp is not None and "T" in stamp


@pytest.mark.capability("sparql_query_update")
@pytest.mark.capability("graph_isolation")
def test_sparql_update_and_graph_isolation(seeded_fuseki: FusekiInstance) -> None:
    default_resp = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?label WHERE { ?s rdfs:label ?label }",
    )
    assert default_resp.status == 200
    default_labels = [b["label"]["value"] for b in default_resp.json()["results"]["bindings"]]
    assert "fuseki integration test item" in default_labels
    assert "named graph test item" not in default_labels

    named_resp = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { GRAPH <http://example.org/namedgraph> { ?s rdfs:label ?label } }",
    )
    assert named_resp.status == 200
    named_labels = [b["label"]["value"] for b in named_resp.json()["results"]["bindings"]]
    assert named_labels == ["named graph test item"]


@pytest.mark.capability("sparql_query_update")
def test_sparql_query_forms_and_content_negotiation(seeded_fuseki: FusekiInstance) -> None:
    # ASK (true & false)
    ask_true = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> ASK { <http://example.org/test/item1> rdfs:label ?l }",
    )
    assert ask_true.status == 200 and ask_true.json()["boolean"] is True

    ask_false = sparql_query(
        seeded_fuseki,
        "ASK { <http://example.org/test/does-not-exist> ?p ?o }",
    )
    assert ask_false.status == 200 and ask_false.json()["boolean"] is False

    # CONSTRUCT (Turtle & JSON-LD)
    construct_q = (
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "CONSTRUCT { <http://example.org/test/item1> rdfs:label ?l } "
        "WHERE { <http://example.org/test/item1> rdfs:label ?l }"
    )
    ttl_resp = sparql_query(seeded_fuseki, construct_q, accept="text/turtle")
    assert ttl_resp.status == 200 and "fuseki integration test item" in ttl_resp.body

    jsonld_resp = sparql_query(seeded_fuseki, construct_q, accept="application/ld+json")
    assert jsonld_resp.status == 200
    parsed_jsonld = json.loads(jsonld_resp.body)
    assert parsed_jsonld and "fuseki integration test item" in jsonld_resp.body

    # DESCRIBE (RDF/XML)
    describe_resp = sparql_query(
        seeded_fuseki,
        "DESCRIBE <http://example.org/test/item1>",
        accept="application/rdf+xml",
    )
    assert describe_resp.status == 200
    root = ET.fromstring(describe_resp.body)  # noqa: S314 - controlled local container response
    assert "RDF" in root.tag and "fuseki integration test item" in describe_resp.body

    # SELECT (CSV)
    csv_resp = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { <http://example.org/test/item1> rdfs:label ?label }",
        accept="text/csv",
    )
    assert csv_resp.status == 200
    csv_lines = [line.strip() for line in csv_resp.body.splitlines() if line.strip()]
    assert csv_lines[0] == "label"
    assert any("fuseki integration test item" in line for line in csv_lines[1:])


@pytest.mark.capability("lucene_fulltext")
def test_lucene_fulltext_text_skos_text_long_and_negative(seeded_fuseki: FusekiInstance) -> None:
    predicate_checks = [
        ("rdfs:label", "integration", "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>"),
        ("skos:prefLabel", "ontology", "PREFIX skos: <http://www.w3.org/2004/02/skos/core#>"),
        ("skos:altLabel", "synonym", "PREFIX skos: <http://www.w3.org/2004/02/skos/core#>"),
        ("rdfs:comment", "text_long", "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>"),
        ("skos:definition", "conceptual", "PREFIX skos: <http://www.w3.org/2004/02/skos/core#>"),
    ]
    for predicate, token, prefix in predicate_checks:
        resp = sparql_query(
            seeded_fuseki,
            f"""
            PREFIX text: <http://jena.apache.org/text#>
            {prefix}
            SELECT ?s ?val WHERE {{ (?s ?score ?val) text:query ({predicate} "{token}") . }}
            """,
        )
        assert resp.status == 200, f"Lucene query failed for {predicate}"
        bindings = resp.json()["results"]["bindings"]
        assert any(token in b["val"]["value"] for b in bindings), f"expected Lucene hit for {predicate} ({token})"

    resp_miss = sparql_query(
        seeded_fuseki,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "definitelynotindexedxyz") . }
        """,
    )
    assert resp_miss.status == 200
    assert resp_miss.json()["results"]["bindings"] == []

    # Verify text:uidField removes deleted triples from Lucene automatically on SPARQL DELETE (#161).
    from integration.helpers import sparql_update

    ins = sparql_update(
        seeded_fuseki,
        """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        INSERT DATA { <http://example.org/test/ephemeral-uid> rdfs:label "ephemeraluidtokendeleteme" . }
        """,
    )
    assert ins.status in {200, 204}
    hit_before = sparql_query(
        seeded_fuseki,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "ephemeraluidtokendeleteme") . }
        """,
    )
    assert hit_before.status == 200
    assert len(hit_before.json()["results"]["bindings"]) == 1

    rem = sparql_update(
        seeded_fuseki,
        """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        DELETE DATA { <http://example.org/test/ephemeral-uid> rdfs:label "ephemeraluidtokendeleteme" . }
        """,
    )
    assert rem.status in {200, 204}
    hit_after = sparql_query(
        seeded_fuseki,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "ephemeraluidtokendeleteme") . }
        """,
    )
    assert hit_after.status == 200
    assert hit_after.json()["results"]["bindings"] == []


@pytest.mark.capability("gsp_read_write")
def test_gsp_default_named_and_delete(seeded_fuseki: FusekiInstance) -> None:
    default_body = (
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        '<http://example.org/test/gsp-default> rdfs:label "gsp default item" .\n'
    )
    post_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/default/data?default",
        body=default_body,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert post_resp is not None and 200 <= post_resp.status < 300

    get_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        "/default/data?default",
        headers={"Accept": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert get_resp is not None and get_resp.status == 200 and "gsp default item" in get_resp.body

    named_graph = "/default/data?graph=http://example.org/gsp-namedgraph"
    named_body = (
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        '<http://example.org/test/gsp-named> rdfs:label "gsp named item" .\n'
    )
    put_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "PUT",
        named_graph,
        body=named_body,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert put_resp is not None and 200 <= put_resp.status < 300

    get_named = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        named_graph,
        headers={"Accept": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert get_named is not None and get_named.status == 200 and "gsp named item" in get_named.body

    del_named = http_request(seeded_fuseki.host, seeded_fuseki.port, "DELETE", named_graph, auth=ADMIN_AUTH)
    assert del_named is not None and 200 <= del_named.status < 300

    after_del = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        named_graph,
        headers={"Accept": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert after_del is not None and (after_del.status == 404 or "gsp named item" not in after_del.body)


@pytest.mark.capability("shacl_validation")
def test_shacl_conforming_and_violating(seeded_fuseki: FusekiInstance) -> None:
    valid_shape = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:LabelShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .\n"
    )
    ok_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/default/shacl?graph=default",
        body=valid_shape,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert ok_resp is not None and ok_resp.status == 200
    assert re.search(r"sh:conforms\s+true\b", ok_resp.body)

    invalid_shape = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix foaf: <http://xmlns.com/foaf/0.1/> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:NameShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path foaf:name ; sh:minCount 1 ] .\n"
    )
    bad_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/default/shacl?graph=default",
        body=invalid_shape,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert bad_resp is not None and bad_resp.status == 200
    assert re.search(r"sh:conforms\s+false\b", bad_resp.body)
    assert "foaf:name" in bad_resp.body


@pytest.mark.capability("persistence_restart")
@pytest.mark.capability("jena_cli_offline")
def test_persistence_across_restart_and_offline_tdb2_cli(seeded_fuseki: FusekiInstance) -> None:
    rt = seeded_fuseki.runtime
    run_cmd([rt, "stop", seeded_fuseki.container], capture=True)
    run_cmd([rt, "start", seeded_fuseki.container], capture=True)
    assert wait_for_healthy(seeded_fuseki.host, seeded_fuseki.port, timeout=45.0) is not None

    persisted = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { <http://example.org/test/item1> rdfs:label ?label }",
    )
    assert persisted.status == 200 and "fuseki integration test item" in persisted.body

    # Stop server to release exclusive TDB2 JVM lock, query volume offline, then restart for fixture hygiene
    run_cmd([rt, "stop", seeded_fuseki.container], capture=True)
    try:
        cli_default = run_cmd(
            [
                rt,
                "run",
                "--rm",
                *ephemeral_label_args(),
                "--entrypoint",
                "tdb2.tdbquery",
                "-v",
                f"{seeded_fuseki.volume}:/fuseki/data",
                seeded_fuseki.image,
                "--loc=/fuseki/data/default",
                "SELECT ?label WHERE { <http://example.org/test/item1> "
                "<http://www.w3.org/2000/01/rdf-schema#label> ?label }",
            ],
            capture=True,
        )
        assert "fuseki integration test item" in cli_default.stdout

        cli_named = run_cmd(
            [
                rt,
                "run",
                "--rm",
                *ephemeral_label_args(),
                "--entrypoint",
                "tdb2.tdbquery",
                "-v",
                f"{seeded_fuseki.volume}:/fuseki/data",
                seeded_fuseki.image,
                "--loc=/fuseki/data/default",
                "SELECT ?label WHERE { GRAPH <http://example.org/namedgraph> "
                "{ <http://example.org/test/item2> <http://www.w3.org/2000/01/rdf-schema#label> ?label } }",
            ],
            capture=True,
        )
        assert "named graph test item" in cli_named.stdout
    finally:
        run_cmd([rt, "start", seeded_fuseki.container], capture=True)
        assert wait_for_healthy(seeded_fuseki.host, seeded_fuseki.port, timeout=45.0) is not None


@pytest.mark.capability("jena_cli_offline")
@pytest.mark.capability("lucene_fulltext")
@pytest.mark.capability("persistence_restart")
def test_tdb2_bulk_load_textindexer_and_compaction(seeded_fuseki: FusekiInstance, tmp_path: Path) -> None:
    """Verify offline tdb2.tdbloader -> jena.textindexer -> tdb2.tdbcompact and online /$/compact."""
    rt = seeded_fuseki.runtime
    import_dir = tmp_path / "bulk-import"
    import_dir.mkdir(mode=0o755)
    nt_file = import_dir / "bulk.nt"
    nt_file.write_text(
        "<http://example.org/test/bulk1> <http://www.w3.org/2000/01/rdf-schema#label> "
        '"offline bulkloaded lucene zebra" .\n',
        encoding="utf-8",
    )
    import_dir.chmod(0o755)
    nt_file.chmod(0o644)

    run_cmd([rt, "stop", seeded_fuseki.container], capture=True)
    try:
        # 1. Offline bulk load into TDB2
        run_cmd(
            [
                rt,
                "run",
                "--rm",
                *ephemeral_label_args(),
                "--read-only",
                "--tmpfs",
                "/tmp:mode=1777",
                "--entrypoint",
                "tdb2.tdbloader",
                "-v",
                f"{seeded_fuseki.volume}:/fuseki/data",
                "-v",
                f"{import_dir}:/import:ro",
                seeded_fuseki.image,
                "--loc=/fuseki/data/default",
                "/import/bulk.nt",
            ],
            capture=True,
        )

        # 2. Offline Lucene re-index so bulk-loaded triples are searchable via text:query
        run_cmd(
            [
                rt,
                "run",
                "--rm",
                *ephemeral_label_args(),
                "--read-only",
                "--tmpfs",
                "/tmp:mode=1777",
                "--entrypoint",
                "/custom-jre/bin/java",
                "-v",
                f"{seeded_fuseki.volume}:/fuseki/data",
                seeded_fuseki.image,
                "-cp",
                "/fuseki/app/fuseki-server.jar",
                "jena.textindexer",
                "--desc=/fuseki/config/config.ttl",
            ],
            capture=True,
        )

        # 3. Offline TDB2 compaction
        run_cmd(
            [
                rt,
                "run",
                "--rm",
                *ephemeral_label_args(),
                "--read-only",
                "--tmpfs",
                "/tmp:mode=1777",
                "--entrypoint",
                "tdb2.tdbcompact",
                "-v",
                f"{seeded_fuseki.volume}:/fuseki/data",
                seeded_fuseki.image,
                "--loc=/fuseki/data/default",
            ],
            capture=True,
        )
    finally:
        run_cmd([rt, "start", seeded_fuseki.container], capture=True)
        assert wait_for_healthy(seeded_fuseki.host, seeded_fuseki.port, timeout=45.0) is not None

    # Verify bulk-loaded triple via SPARQL SELECT and Lucene fulltext search
    bulk_sparql = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { <http://example.org/test/bulk1> rdfs:label ?label }",
    )
    assert bulk_sparql.status == 200 and "offline bulkloaded lucene zebra" in bulk_sparql.body

    bulk_lucene = sparql_query(
        seeded_fuseki,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s ?label WHERE { (?s ?score ?label) text:query (rdfs:label "zebra") . }
        """,
    )
    assert bulk_lucene.status == 200
    assert any("zebra" in b["label"]["value"] for b in bulk_lucene.json()["results"]["bindings"])

    # 4. Online compaction via admin API (/$/compact/default)
    compact_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/$/compact/default",
        auth=ADMIN_AUTH,
    )
    assert compact_resp is not None and compact_resp.status == 200

    # Verify data remains intact after online compaction
    post_compact = sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { <http://example.org/test/item1> rdfs:label ?label }",
    )
    assert post_compact.status == 200 and "fuseki integration test item" in post_compact.body


@pytest.mark.capability("admin_backup_volume")
def test_admin_backup_writes_to_persistent_volume_via_symlink(seeded_fuseki: FusekiInstance) -> None:
    """Verify POST /$/backup/default writes a valid .nq.gz into persistent FUSEKI_BACKUPS via symlink."""
    rt = seeded_fuseki.runtime

    # Confirm $FUSEKI_BASE/backups is symlinked to persistent /fuseki/data/backups (not RAM tmpfs)
    link_res = run_cmd([rt, "exec", seeded_fuseki.container, "readlink", "/fuseki/run/backups"], capture=True)
    assert link_res.stdout.strip() == "/fuseki/data/backups"

    bk_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/$/backup/default",
        auth=ADMIN_AUTH,
    )
    assert bk_resp is not None and bk_resp.status == 200
    task_id = bk_resp.json()["taskId"]

    deadline = time.monotonic() + 30.0
    finished = False
    while time.monotonic() < deadline:
        t_resp = http_request(seeded_fuseki.host, seeded_fuseki.port, "GET", f"/$/tasks/{task_id}", auth=ADMIN_AUTH)
        assert t_resp is not None and t_resp.status == 200
        tdata = t_resp.json()
        if tdata.get("finished"):
            assert tdata.get("success") is True, f"backup task failed: {tdata}"
            finished = True
            break
        time.sleep(0.2)
    assert finished, f"backup task {task_id} did not finish in time"

    list_res = run_cmd(
        [rt, "exec", seeded_fuseki.container, "sh", "-c", "ls -1 /fuseki/data/backups/default_*.nq.gz"],
        capture=True,
    )
    files = [line.strip() for line in list_res.stdout.splitlines() if line.strip()]
    assert files, "expected at least one default_*.nq.gz file inside persistent /fuseki/data/backups"

    raw_gz = subprocess.run(
        [rt, "exec", seeded_fuseki.container, "cat", files[-1]],
        capture_output=True,
        check=True,
    ).stdout
    nq_text = gzip.decompress(raw_gz).decode("utf-8")
    assert "fuseki integration test item" in nq_text
    assert "http://example.org/namedgraph" in nq_text
