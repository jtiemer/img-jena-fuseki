"""End-to-end container integration tests (run via `uv run pytest -m integration -v`)."""

import base64
import contextlib
import gzip
import ipaddress
import json
import re
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from perfectly_good_fuseki.auth import format_shiro_user_entry
from perfectly_good_fuseki.backup import (
    AzureBlobBackupTarget,
    AzureBlobTargetConfig,
    BackupConfig,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    PipelineConfig,
    PutObjectMetadata,
    RetentionConfig,
    RetentionTier,
    S3BackupTarget,
    S3TargetConfig,
    SecretRef,
    TargetError,
    generate_x25519_keypair,
    list_backups,
    run_backup,
    run_restore,
    verify_backup,
)
from perfectly_good_fuseki.common import DEFAULT_HOST, find_repo_root, run_cmd
from perfectly_good_fuseki.container import find_free_port
from perfectly_good_fuseki.http_client import FusekiResponse, http_request, ping_fuseki, wait_for_healthy

if TYPE_CHECKING:
    from conftest import FusekiInstance

ROOT_DIR = find_repo_root()
ADMIN_AUTH = ("admin", "change-me")
RW_USER_AUTH = ("rw_user", "change-me")
RO_USER_AUTH = ("ro_user", "change-me")
BACKUP_USER_AUTH = ("backup_user", "change-me")
MOTO_TEST_CREDS = ("testing", "testing")

pytestmark = pytest.mark.integration


def _sparql_query(
    inst: FusekiInstance,
    sparql: str,
    *,
    auth: tuple[str, str] | None = ADMIN_AUTH,
    accept: str = "application/sparql-results+json",
) -> FusekiResponse:
    qs = urllib.parse.urlencode({"query": sparql})
    resp = http_request(
        inst.host,
        inst.port,
        "GET",
        f"/default/query?{qs}",
        headers={"Accept": accept},
        auth=auth,
    )
    assert resp is not None, "failed to reach Fuseki /default/query"
    return resp


def _sparql_update(
    inst: FusekiInstance,
    update: str,
    *,
    auth: tuple[str, str] | None = ADMIN_AUTH,
) -> FusekiResponse:
    body = urllib.parse.urlencode({"update": update})
    resp = http_request(
        inst.host,
        inst.port,
        "POST",
        "/default/update",
        body=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        auth=auth,
    )
    assert resp is not None, "failed to reach Fuseki /default/update"
    return resp


@pytest.fixture(scope="module")
def seeded_fuseki(fuseki_instance: FusekiInstance) -> FusekiInstance:
    """Seed baseline default-graph and named-graph triples so tests are order-independent."""
    upd = _sparql_update(
        fuseki_instance,
        """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        INSERT DATA {
          <http://example.org/test/item1> rdfs:label "fuseki integration test item" ;
                                          skos:prefLabel "preferred ontology concept" ;
                                          skos:altLabel "alternate synonym term" ;
                                          rdfs:comment "detailed description for text_long index" ;
                                          skos:definition "formal conceptual definition for long search" .
          GRAPH <http://example.org/namedgraph> {
            <http://example.org/test/item2> rdfs:label "named graph test item" .
          }
        }
        """,
    )
    assert upd.status in {200, 204}
    return fuseki_instance


# ── Tier 1: OCI Image Contract & Read-Only Rootfs Enforcement ────────────────


@pytest.mark.capability("oci_contract")
@pytest.mark.capability("read_only_rootfs")
def test_oci_image_metadata_and_filesystem_contract(runtime: str, test_image: str) -> None:
    inspected = json.loads(run_cmd([runtime, "image", "inspect", test_image], capture=True).stdout)[0]
    cfg = inspected.get("Config") or {}

    assert cfg.get("User") == "10001:10001"
    assert cfg.get("Entrypoint") == ["/entrypoint.sh"]
    assert "3030/tcp" in (cfg.get("ExposedPorts") or {})
    assert "/fuseki/data" in (cfg.get("Volumes") or {})
    env_list = cfg.get("Env") or []
    assert any(item == "JAVA_HOME=/custom-jre" for item in env_list)
    assert any(item == "JENA_HOME=/fuseki/app/jena-cli" for item in env_list)
    assert any(item == "JVM_ARGS=-XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0" for item in env_list)

    labels = cfg.get("Labels") or {}
    assert labels.get("org.opencontainers.image.title") == "perfectly-good-fuseki"
    assert labels.get("org.opencontainers.image.licenses") == "Apache-2.0"
    assert str(labels.get("org.opencontainers.image.source", "")).startswith("https://")
    assert labels.get("org.opencontainers.image.version")
    assert labels.get("org.opencontainers.image.revision")
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(labels.get("io.github.jtiemer.fuseki.version", "")))

    healthcheck = cfg.get("Healthcheck")
    if runtime == "docker" or healthcheck is not None:
        assert healthcheck is not None, "Docker image must embed HEALTHCHECK config"
        assert any("/$/ping" in str(part) for part in (healthcheck.get("Test") or []))

    probe = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *ephemeral_label_args(),
            "--read-only",
            "--entrypoint",
            "sh",
            test_image,
            "-c",
            "set -eu; "
            'test "$(id -u)" = "10001"; '
            'test "$(id -g)" = "10001"; '
            "! touch /fuseki/app/.ro-probe 2>/dev/null; "
            "! touch /fuseki/config/.ro-probe 2>/dev/null; "
            "! touch /etc/.ro-probe 2>/dev/null; "
            "/custom-jre/bin/java $JVM_ARGS -XX:+PrintFlagsFinal -version 2>&1 "
            "| grep -E 'UseContainerSupport|InitialRAMPercentage|MaxRAMPercentage'; "
            "tdb2.tdbquery --version 2>&1; "
            'bad=$(find /fuseki -type f \\( -name "*.bat" -o -name "*.cmd" -o -name "*.exe" \\)); '
            'test -z "$bad"',
        ],
        capture=True,
    )
    assert "Jena" in probe.stdout
    assert re.search(r"UseContainerSupport\s*=\s*true", probe.stdout)
    assert re.search(r"InitialRAMPercentage\s*=\s*25\.0", probe.stdout)
    assert re.search(r"MaxRAMPercentage\s*=\s*75\.0", probe.stdout)


# ── Tier 2 & 3: Live Fuseki Runtime, Security, RDF, Lucene, SHACL, GSP ───────


@pytest.mark.capability("health_ping")
def test_health_ping_unauthenticated(fuseki_instance: FusekiInstance) -> None:
    stamp = ping_fuseki(fuseki_instance.host, fuseki_instance.port)
    assert stamp is not None and "T" in stamp


@pytest.mark.capability("sparql_query_update")
@pytest.mark.capability("graph_isolation")
def test_sparql_update_and_graph_isolation(seeded_fuseki: FusekiInstance) -> None:
    default_resp = _sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?label WHERE { ?s rdfs:label ?label }",
    )
    assert default_resp.status == 200
    default_labels = [b["label"]["value"] for b in default_resp.json()["results"]["bindings"]]
    assert "fuseki integration test item" in default_labels
    assert "named graph test item" not in default_labels

    named_resp = _sparql_query(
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
    ask_true = _sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> ASK { <http://example.org/test/item1> rdfs:label ?l }",
    )
    assert ask_true.status == 200 and ask_true.json()["boolean"] is True

    ask_false = _sparql_query(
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
    ttl_resp = _sparql_query(seeded_fuseki, construct_q, accept="text/turtle")
    assert ttl_resp.status == 200 and "fuseki integration test item" in ttl_resp.body

    jsonld_resp = _sparql_query(seeded_fuseki, construct_q, accept="application/ld+json")
    assert jsonld_resp.status == 200
    parsed_jsonld = json.loads(jsonld_resp.body)
    assert parsed_jsonld and "fuseki integration test item" in jsonld_resp.body

    # DESCRIBE (RDF/XML)
    describe_resp = _sparql_query(
        seeded_fuseki,
        "DESCRIBE <http://example.org/test/item1>",
        accept="application/rdf+xml",
    )
    assert describe_resp.status == 200
    root = ET.fromstring(describe_resp.body)  # noqa: S314 - controlled local container response
    assert "RDF" in root.tag and "fuseki integration test item" in describe_resp.body

    # SELECT (CSV)
    csv_resp = _sparql_query(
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
        resp = _sparql_query(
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

    resp_miss = _sparql_query(
        seeded_fuseki,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s WHERE { (?s ?score) text:query (rdfs:label "definitelynotindexedxyz") . }
        """,
    )
    assert resp_miss.status == 200
    assert resp_miss.json()["results"]["bindings"] == []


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


@pytest.mark.capability("shiro_rbac")
def test_shiro_rbac_enforcement(seeded_fuseki: FusekiInstance) -> None:
    """Verify full (principal, endpoint, HTTP verb) RBAC truth table and failure modes."""
    forbid_ttl = '<http://example.org/forbid> <http://example.org/p> "no" .\n'
    forbid_update = 'INSERT DATA { <http://example.org/forbid> <http://example.org/p> "no" . }'
    shacl_valid = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:LabelShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .\n"
    )
    shacl_invalid = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix foaf: <http://xmlns.com/foaf/0.1/> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:NameShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path foaf:name ; sh:minCount 1 ] .\n"
    )
    select_qs = urllib.parse.urlencode({"query": "SELECT * WHERE {} LIMIT 1"})
    update_form = urllib.parse.urlencode({"update": forbid_update})

    # 1. /$/ping is reachable (200) anonymously and with every valid principal
    for principal in (None, BACKUP_USER_AUTH, RO_USER_AUTH, RW_USER_AUTH, ADMIN_AUTH):
        ping_resp = http_request(seeded_fuseki.host, seeded_fuseki.port, "GET", "/$/ping", auth=principal)
        assert ping_resp is not None and ping_resp.status == 200

    # 2. Anonymous requests rejected with 401 on EVERY protected endpoint and verb
    anon_protected: list[tuple[str, str, str | None, dict[str, str] | None]] = [
        ("GET", f"/default/query?{select_qs}", None, {"Accept": "application/sparql-results+json"}),
        ("POST", "/default/update", update_form, {"Content-Type": "application/x-www-form-urlencoded"}),
        ("GET", "/default/get?default", None, {"Accept": "text/turtle"}),
        ("POST", "/default/get?default", forbid_ttl, {"Content-Type": "text/turtle"}),
        ("GET", "/default/data?default", None, {"Accept": "text/turtle"}),
        ("POST", "/default/data?default", forbid_ttl, {"Content-Type": "text/turtle"}),
        ("PUT", "/default/data?default", forbid_ttl, {"Content-Type": "text/turtle"}),
        ("DELETE", "/default/data?default", None, None),
        ("POST", "/default/shacl?graph=default", shacl_valid, {"Content-Type": "text/turtle"}),
        ("POST", "/default", forbid_update, {"Content-Type": "application/sparql-update"}),
        ("GET", "/$/server", None, None),
        ("GET", "/$/datasets", None, None),
        ("GET", "/$/stats", None, None),
        ("POST", "/$/backup/default", None, None),
        ("POST", "/$/compact/default", None, None),
    ]
    for method, path, body, headers in anon_protected:
        resp = http_request(seeded_fuseki.host, seeded_fuseki.port, method, path, body=body, headers=headers, auth=None)
        assert resp is not None and resp.status == 401, f"expected 401 for anon {method} {path}, got {resp}"

    # 3. Bad passwords, removed 'reader' user, and unknown users rejected with 401
    for bad_auth in (
        ("admin", "wrong-pass"),
        ("rw_user", "wrong-pass"),
        ("ro_user", "wrong-pass"),
        ("backup_user", "wrong-pass"),
        ("reader", "change-me"),
        ("ghost", "change-me"),
    ):
        assert _sparql_query(seeded_fuseki, "SELECT * WHERE {} LIMIT 1", auth=bad_auth).status == 401

    # 3b. Dedicated backup_user: allowed ONLY on GET /default/get (including N-Quads MVCC export);
    #     405 on POST/PUT/DELETE /default/get; 403 on /query, /shacl, /update, /data, POST /default, and /$/**.
    nq_resp = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        "/default/get",
        headers={"Accept": "application/n-quads"},
        auth=BACKUP_USER_AUTH,
    )
    assert nq_resp is not None and nq_resp.status == 200
    assert "fuseki integration test item" in nq_resp.body
    assert "http://example.org/namedgraph" in nq_resp.body

    for write_method in ("POST", "PUT", "DELETE"):
        has_body = write_method in {"POST", "PUT"}
        refused = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            write_method,
            "/default/get?default",
            body=forbid_ttl if has_body else None,
            headers={"Content-Type": "text/turtle"} if has_body else None,
            auth=BACKUP_USER_AUTH,
        )
        assert refused is not None and refused.status == 405

    assert _sparql_query(seeded_fuseki, "SELECT * WHERE {} LIMIT 1", auth=BACKUP_USER_AUTH).status == 403
    assert _sparql_update(seeded_fuseki, forbid_update, auth=BACKUP_USER_AUTH).status == 403
    bk_shacl = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "POST",
        "/default/shacl?graph=default",
        body=shacl_valid,
        headers={"Content-Type": "text/turtle"},
        auth=BACKUP_USER_AUTH,
    )
    assert bk_shacl is not None and bk_shacl.status == 403
    for method in ("GET", "POST", "PUT", "DELETE"):
        has_body = method in {"POST", "PUT"}
        resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            method,
            "/default/data?default",
            body=forbid_ttl if has_body else None,
            headers={"Content-Type": "text/turtle"} if has_body else None,
            auth=BACKUP_USER_AUTH,
        )
        assert resp is not None and resp.status == 403, f"expected 403 for backup_user {method} /default/data"

    # 4. Read endpoints (/query + Lucene, GET /get, /shacl valid & invalid) work for ALL 3 roles,
    #    and read-only GSP /get refuses POST/PUT/DELETE with 405 for ALL 3 roles (even admin).
    for role_name, auth in (("ro_user", RO_USER_AUTH), ("rw_user", RW_USER_AUTH), ("admin", ADMIN_AUTH)):
        q_resp = _sparql_query(
            seeded_fuseki,
            """
            PREFIX text: <http://jena.apache.org/text#>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            SELECT ?s ?label WHERE { (?s ?score ?label) text:query (rdfs:label "integration") . }
            """,
            auth=auth,
        )
        assert q_resp.status == 200, f"{role_name} Lucene query failed"
        assert any("integration" in b["label"]["value"] for b in q_resp.json()["results"]["bindings"])

        get_resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "GET",
            "/default/get?default",
            headers={"Accept": "text/turtle"},
            auth=auth,
        )
        assert get_resp is not None and get_resp.status == 200, f"{role_name} GET /default/get failed"

        for write_method in ("POST", "PUT", "DELETE"):
            has_body = write_method in {"POST", "PUT"}
            refused = http_request(
                seeded_fuseki.host,
                seeded_fuseki.port,
                write_method,
                "/default/get?default",
                body=forbid_ttl if has_body else None,
                headers={"Content-Type": "text/turtle"} if has_body else None,
                auth=auth,
            )
            assert refused is not None and refused.status == 405, (
                f"expected 405 for {role_name} {write_method} /default/get, got {refused}"
            )

        ok_shacl = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "POST",
            "/default/shacl?graph=default",
            body=shacl_valid,
            headers={"Content-Type": "text/turtle"},
            auth=auth,
        )
        assert ok_shacl is not None and ok_shacl.status == 200 and re.search(r"sh:conforms\s+true\b", ok_shacl.body)

        bad_shacl = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "POST",
            "/default/shacl?graph=default",
            body=shacl_invalid,
            headers={"Content-Type": "text/turtle"},
            auth=auth,
        )
        assert bad_shacl is not None and bad_shacl.status == 200 and re.search(r"sh:conforms\s+false\b", bad_shacl.body)

    # 5. ro_user strictly denied (403) on SPARQL update and all 4 GSP /data verbs
    assert _sparql_update(seeded_fuseki, forbid_update, auth=RO_USER_AUTH).status == 403
    for method in ("GET", "POST", "PUT", "DELETE"):
        has_body = method in {"POST", "PUT"}
        resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            method,
            "/default/data?default",
            body=forbid_ttl if has_body else None,
            headers={"Content-Type": "text/turtle"} if has_body else None,
            auth=RO_USER_AUTH,
        )
        assert resp is not None and resp.status == 403, f"expected 403 for ro_user {method} /default/data"

    # 6. rw_user allowed on SPARQL update (INSERT + DELETE) and all 4 GSP /data verbs (POST, PUT, GET, DELETE)
    assert _sparql_update(
        seeded_fuseki,
        'INSERT DATA { <http://example.org/rw-probe> <http://example.org/p> "ok" . }',
        auth=RW_USER_AUTH,
    ).status in {200, 204}
    assert _sparql_update(
        seeded_fuseki,
        'DELETE DATA { <http://example.org/rw-probe> <http://example.org/p> "ok" . }',
        auth=RW_USER_AUTH,
    ).status in {200, 204}

    rw_gsp_path = "/default/data?graph=http://example.org/rw-gsp-probe"
    for method, body in (
        ("POST", '<http://example.org/rw-gsp> <http://example.org/p> "post" .\n'),
        ("PUT", '<http://example.org/rw-gsp> <http://example.org/p> "put" .\n'),
    ):
        resp = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            method,
            rw_gsp_path,
            body=body,
            headers={"Content-Type": "text/turtle"},
            auth=RW_USER_AUTH,
        )
        assert resp is not None and 200 <= resp.status < 300, f"rw_user {method} /default/data failed: {resp}"
    rw_gsp_get = http_request(
        seeded_fuseki.host,
        seeded_fuseki.port,
        "GET",
        rw_gsp_path,
        headers={"Accept": "text/turtle"},
        auth=RW_USER_AUTH,
    )
    assert rw_gsp_get is not None and rw_gsp_get.status == 200 and '"put"' in rw_gsp_get.body
    rw_gsp_del = http_request(seeded_fuseki.host, seeded_fuseki.port, "DELETE", rw_gsp_path, auth=RW_USER_AUTH)
    assert rw_gsp_del is not None and 200 <= rw_gsp_del.status < 300

    # 7. backup_user, ro_user, and rw_user strictly denied (403) on dataset-root POST /* and ALL /$/** endpoints
    admin_paths = (
        ("GET", "/$/server"),
        ("GET", "/$/datasets"),
        ("GET", "/$/stats"),
        ("POST", "/$/backup/default"),
        ("POST", "/$/compact/default"),
    )
    for role_name, auth in (("backup_user", BACKUP_USER_AUTH), ("ro_user", RO_USER_AUTH), ("rw_user", RW_USER_AUTH)):
        root_post = http_request(
            seeded_fuseki.host,
            seeded_fuseki.port,
            "POST",
            "/default",
            body=forbid_update,
            headers={"Content-Type": "application/sparql-update"},
            auth=auth,
        )
        assert root_post is not None and root_post.status == 403, f"expected 403 for {role_name} POST /default"
        for method, admin_path in admin_paths:
            resp = http_request(seeded_fuseki.host, seeded_fuseki.port, method, admin_path, auth=auth)
            assert resp is not None and resp.status == 403, f"expected 403 for {role_name} {method} {admin_path}"

    # 8. Admin allowed on control-plane inspection endpoints (/$/server, /$/datasets, /$/stats)
    for admin_get_path in ("/$/server", "/$/datasets", "/$/stats"):
        resp = http_request(seeded_fuseki.host, seeded_fuseki.port, "GET", admin_get_path, auth=ADMIN_AUTH)
        assert resp is not None and resp.status == 200, f"expected 200 for admin GET {admin_get_path}"

    # 9. Verify NONE of the rejected write attempts (anon, ro_user, rw_user, or 405 /get) mutated the dataset
    verify_clean = _sparql_query(
        seeded_fuseki,
        "SELECT ?o WHERE { <http://example.org/forbid> ?p ?o }",
        auth=ADMIN_AUTH,
    )
    assert verify_clean.status == 200
    assert verify_clean.json()["results"]["bindings"] == []


@pytest.mark.capability("persistence_restart")
@pytest.mark.capability("jena_cli_offline")
def test_persistence_across_restart_and_offline_tdb2_cli(seeded_fuseki: FusekiInstance) -> None:
    rt = seeded_fuseki.runtime
    run_cmd([rt, "stop", seeded_fuseki.container], capture=True)
    run_cmd([rt, "start", seeded_fuseki.container], capture=True)
    assert wait_for_healthy(seeded_fuseki.host, seeded_fuseki.port, timeout=45.0) is not None

    persisted = _sparql_query(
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
    bulk_sparql = _sparql_query(
        seeded_fuseki,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { <http://example.org/test/bulk1> rdfs:label ?label }",
    )
    assert bulk_sparql.status == 200 and "offline bulkloaded lucene zebra" in bulk_sparql.body

    bulk_lucene = _sparql_query(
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
    post_compact = _sparql_query(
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


# ── Standalone Security, Config Override & Structured Logging Probes ─────────


@pytest.mark.capability("fail_closed_defaults")
def test_fail_closed_on_shipped_default_credentials_full_and_partial(
    runtime: str,
    test_image: str,
    tmp_path: Path,
) -> None:
    # 1) Unmodified image defaults must fail closed
    labels = ephemeral_label_args()
    res = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *labels,
            "--read-only",
            "--tmpfs",
            "/fuseki/run:mode=1777",
            "--tmpfs",
            "/tmp:mode=1777",
            test_image,
        ],
        capture=True,
        check=False,
    )
    assert res.returncode != 0
    assert "Refusing to start with shipped default credentials" in (res.stderr + res.stdout)

    # 2) Partial overrides: rotating three users while leaving ANY single shipped hash must STILL fail closed
    shipped_shiro = (ROOT_DIR / "config" / "shiro.ini").read_text(encoding="utf-8")
    all_users = (("admin", "admin"), ("rw_user", "write"), ("ro_user", "read"), ("backup_user", "backup"))
    for leftover_user, _ in all_users:
        cfg_dir = tmp_path / f"partial-override-{leftover_user}"
        cfg_dir.mkdir(mode=0o755)
        shutil.copy(ROOT_DIR / "config" / "config.ttl", cfg_dir / "config.ttl")
        shutil.copy(ROOT_DIR / "config" / "log4j2.xml", cfg_dir / "log4j2.xml")
        partial_shiro = shipped_shiro
        for user, roles in all_users:
            if user == leftover_user:
                continue
            partial_shiro = re.sub(
                rf"^{user}\s*=.*$",
                format_shiro_user_entry(user, f"rotated-{user}-pass", roles=roles, iterations=1000),
                partial_shiro,
                flags=re.MULTILINE,
            )
        (cfg_dir / "shiro.ini").write_text(partial_shiro, encoding="utf-8")
        cfg_dir.chmod(0o755)
        for f in cfg_dir.iterdir():
            f.chmod(0o644)

        partial_res = run_cmd(
            [
                runtime,
                "run",
                "--rm",
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-v",
                f"{cfg_dir}:/fuseki/config:ro",
                test_image,
            ],
            capture=True,
            check=False,
        )
        assert partial_res.returncode != 0, f"expected fail-closed when shipped {leftover_user} hash remains"
        assert "Refusing to start with shipped default credentials" in (partial_res.stderr + partial_res.stdout)


@pytest.mark.capability("read_only_rootfs")
def test_require_lucene_guard_blocks_missing_text_dataset(runtime: str, test_image: str, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(mode=0o755)
    (cfg_dir / "config.ttl").write_text("# intentionally missing text dataset\n", encoding="utf-8")
    (cfg_dir / "shiro.ini").write_text(
        "[main]\n[users]\n" + format_shiro_user_entry("admin", "custom", iterations=1000) + "\n[roles]\nadmin = *\n",
        encoding="utf-8",
    )
    shutil.copy(ROOT_DIR / "config" / "log4j2.xml", cfg_dir / "log4j2.xml")
    cfg_dir.chmod(0o755)
    for f in cfg_dir.iterdir():
        f.chmod(0o644)

    res = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *ephemeral_label_args(),
            "--read-only",
            "--tmpfs",
            "/fuseki/run:mode=1777",
            "--tmpfs",
            "/tmp:mode=1777",
            "-v",
            f"{cfg_dir}:/fuseki/config:ro",
            test_image,
        ],
        capture=True,
        check=False,
    )
    assert res.returncode != 0
    assert "fulltext indexing is required by default" in (res.stderr + res.stdout)


@pytest.mark.capability("config_override")
@pytest.mark.capability("json_logging_exceptions")
def test_custom_config_override_and_console_json_logs(runtime: str, test_image: str, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "override-cfg"
    cfg_dir.mkdir(mode=0o755)
    shutil.copy(ROOT_DIR / "config" / "config.ttl", cfg_dir / "config.ttl")
    shutil.copy(ROOT_DIR / "config" / "log4j2.xml", cfg_dir / "log4j2.xml")
    (cfg_dir / "shiro.ini").write_text(
        "[main]\n"
        "passwordService = org.apache.shiro.authc.credential.DefaultPasswordService\n"
        "passwordMatcher = org.apache.shiro.authc.credential.PasswordMatcher\n"
        "passwordMatcher.passwordService = $passwordService\n"
        "pwRealm = org.apache.shiro.realm.text.IniRealm\n"
        "pwRealm.credentialsMatcher = $passwordMatcher\n"
        "pwRealm.resourcePath = file:/fuseki/run/shiro.ini\n"
        "securityManager.realms = $pwRealm\n\n"
        "[users]\n"
        f"{format_shiro_user_entry('admin', 'custom-override-pass', roles='admin', iterations=1000)}\n\n"
        "[roles]\nadmin = *\n\n"
        "[urls]\n/$/ping = anon\n/** = authcBasic, roles[admin]\n",
        encoding="utf-8",
    )
    cfg_dir.chmod(0o755)
    for f in cfg_dir.iterdir():
        f.chmod(0o644)

    suffix = uuid.uuid4().hex[:8]
    cname = f"pgfuseki-it-override-{suffix}"
    vname = f"pgfuseki-it-override-data-{suffix}"
    port = find_free_port(DEFAULT_HOST, 3040)
    labels = ephemeral_label_args()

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
                "JVM_ARGS=-Dlog.appender=ConsoleJson -Xms256m -Xmx512m",
                "-p",
                f"{port}:3030",
                "-v",
                f"{cfg_dir}:/fuseki/config:ro",
                "-v",
                f"{vname}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, port, timeout=45.0) is not None

        qs = urllib.parse.urlencode({"query": "SELECT * WHERE {} LIMIT 1"})
        old_resp = http_request(DEFAULT_HOST, port, "GET", f"/default/query?{qs}", auth=ADMIN_AUTH)
        new_resp = http_request(
            DEFAULT_HOST,
            port,
            "GET",
            f"/default/query?{qs}",
            auth=("admin", "custom-override-pass"),
        )
        assert old_resp is not None and old_resp.status == 401
        assert new_resp is not None and new_resp.status == 200

        logs = run_cmd([runtime, "logs", cname], capture=True).stdout
        lines = [line for line in logs.splitlines() if line.strip()]
        assert lines, "expected ConsoleJson startup/request log lines"
        for line in lines:
            obj = json.loads(line)
            for key in ("time", "level", "thread", "logger", "message", "exception"):
                assert key in obj
    finally:
        teardown_ephemeral(runtime, container=cname, volume=vname)


@pytest.mark.capability("json_logging_exceptions")
def test_console_json_encodes_java_exception_stack_traces(runtime: str, test_image: str, tmp_path: Path) -> None:
    if shutil.which("javac") is None:
        pytest.skip("javac not available on host; skipping SLF4J Java exception probe")

    probe_dir = tmp_path / "probe"
    probe_dir.mkdir(mode=0o755)
    jar_path = probe_dir / "fuseki-server.jar"
    with jar_path.open("wb") as fh:
        subprocess.run(
            [
                runtime,
                "run",
                "--rm",
                *ephemeral_label_args(),
                "--entrypoint",
                "cat",
                test_image,
                "/fuseki/app/fuseki-server.jar",
            ],
            stdout=fh,
            check=True,
        )

    java_src = probe_dir / "JsonExceptionProbe.java"
    java_src.write_text(
        "import org.slf4j.Logger;\n"
        "import org.slf4j.LoggerFactory;\n"
        "public class JsonExceptionProbe {\n"
        "  public static void main(String[] args) {\n"
        '    Logger log = LoggerFactory.getLogger("test.json.exception");\n'
        '    log.error("synthetic failure", new RuntimeException("boom\\n\\"quoted\\""));\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    javac_ver_out = run_cmd(["javac", "-version"], capture=True).stdout
    ver_match = re.search(r"(\d+)", javac_ver_out)
    host_jdk_major = int(ver_match.group(1)) if ver_match else 0
    javac_cmd = ["javac"]
    if host_jdk_major > 25:
        javac_cmd.extend(["--release", "21"])
    javac_cmd.extend(["-cp", str(jar_path), "-d", str(probe_dir), str(java_src)])
    run_cmd(javac_cmd, capture=True)
    jar_path.unlink()
    probe_dir.chmod(0o755)
    (probe_dir / "JsonExceptionProbe.class").chmod(0o644)

    res = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *ephemeral_label_args(),
            "--read-only",
            "--tmpfs",
            "/tmp:mode=1777",
            "--entrypoint",
            "/custom-jre/bin/java",
            "-v",
            f"{probe_dir}:/probe:ro",
            test_image,
            "-Dlog4j.configurationFile=/fuseki/config/log4j2.xml",
            "-Dlog.appender=ConsoleJson",
            "-cp",
            "/probe:/fuseki/app/fuseki-server.jar",
            "JsonExceptionProbe",
        ],
        capture=True,
    )
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    assert lines, "expected ConsoleJson output from JsonExceptionProbe"
    parsed = [json.loads(line) for line in lines]
    matches = [
        obj
        for obj in parsed
        if obj.get("message") == "synthetic failure"
        and "RuntimeException" in obj.get("exception", "")
        and "JsonExceptionProbe.main" in obj.get("exception", "")
    ]
    assert matches, f"expected JSON-encoded exception stack trace in logs: {parsed}"


@pytest.mark.capability("dataset_name_override")
def test_dataset_name_happy_paths_warning_and_fail_closed_validation(
    runtime: str,
    test_image: str,
    tmp_path: Path,
) -> None:
    """Verify DATASET_NAME shipped/template happy paths, ignored-override warning, and fail-closed rejection."""
    # 1. Fail-closed rejection of unsafe / malformed DATASET_NAME values (batched in one read-only
    #    container invocation to avoid unnecessary Podman/journald event bursts).
    labels = ephemeral_label_args()
    invalid_names = (
        "../escape",
        "foo/bar",
        'bad" ; fuseki:name "pwn',
        "-leading-dash",
        "has space",
        "foo;bar",
        " ",
        "foo\nbar",
    )
    batch_res = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *labels,
            "--read-only",
            "--tmpfs",
            "/fuseki/run:mode=1777",
            "--tmpfs",
            "/tmp:mode=1777",
            "--entrypoint",
            "sh",
            test_image,
            "-c",
            'for bad in "$@"; do '
            '  out=$(ALLOW_DEFAULT_CREDENTIALS=true DATASET_NAME="$bad" /entrypoint.sh 2>&1) && { '
            '    echo "UNEXPECTED_PASS:$bad" >&2; exit 1; '
            "  }; "
            '  case "$out" in *"Invalid DATASET_NAME"*) ;; *) echo "MISSING_ERROR:$bad:$out" >&2; exit 1 ;; esac; '
            "done",
            "--",
            *invalid_names,
        ],
        capture=True,
        check=False,
    )
    assert batch_res.returncode == 0, f"DATASET_NAME fail-closed check failed: {batch_res.stderr + batch_res.stdout}"

    # 2. Happy path 1: shipped config + DATASET_NAME=my_graph-1 on --read-only rootfs
    suffix = uuid.uuid4().hex[:8]
    cname1 = f"pgfuseki-it-ds1-{suffix}"
    vname1 = f"pgfuseki-it-ds1-data-{suffix}"
    port1 = find_free_port(DEFAULT_HOST, 3050)
    run_cmd([runtime, "volume", "create", *labels, vname1], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname1,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "DATASET_NAME=my_graph-1",
                "-p",
                f"{port1}:3030",
                "-v",
                f"{vname1}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, port1, timeout=45.0) is not None

        # rw_user can write to /my_graph-1/update; ro_user is forbidden (403)
        upd_body = urllib.parse.urlencode(
            {
                "update": (
                    "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
                    'INSERT DATA { <http://example.org/ds/1> rdfs:label "custom dataset lucene probe" . }'
                )
            }
        )
        rw_upd = http_request(
            DEFAULT_HOST,
            port1,
            "POST",
            "/my_graph-1/update",
            body=upd_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=RW_USER_AUTH,
        )
        assert rw_upd is not None and rw_upd.status in {200, 204}

        ro_upd = http_request(
            DEFAULT_HOST,
            port1,
            "POST",
            "/my_graph-1/update",
            body=upd_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=RO_USER_AUTH,
        )
        assert ro_upd is not None and ro_upd.status == 403

        # ro_user can query /my_graph-1/query via Lucene fulltext; /default/query returns 404
        lucene_qs = urllib.parse.urlencode(
            {
                "query": (
                    "PREFIX text: <http://jena.apache.org/text#> "
                    "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
                    'SELECT ?label WHERE { (?s ?score ?label) text:query (rdfs:label "probe") . }'
                )
            }
        )
        q_ok = http_request(
            DEFAULT_HOST,
            port1,
            "GET",
            f"/my_graph-1/query?{lucene_qs}",
            headers={"Accept": "application/sparql-results+json"},
            auth=RO_USER_AUTH,
        )
        assert q_ok is not None and q_ok.status == 200
        assert any("probe" in b["label"]["value"] for b in q_ok.json()["results"]["bindings"])

        q_old = http_request(DEFAULT_HOST, port1, "GET", f"/default/query?{lucene_qs}", auth=ADMIN_AUTH)
        assert q_old is not None and q_old.status == 404

        # Verify storage & Lucene dirs were created under /fuseki/data/my_graph-1* (not default)
        dir_probe = run_cmd(
            [
                runtime,
                "exec",
                cname1,
                "sh",
                "-c",
                "test -d /fuseki/data/my_graph-1 && test -d /fuseki/data/my_graph-1-lucene "
                "&& ! test -e /fuseki/data/default",
            ],
            capture=True,
            check=False,
        )
        assert dir_probe.returncode == 0, f"unexpected data directories: {dir_probe.stderr}"
    finally:
        teardown_ephemeral(runtime, container=cname1, volume=vname1)

    # 3. Happy path 2: custom :ro mounted config.ttl with explicit ${DATASET_NAME} placeholder
    tpl_dir = tmp_path / "tpl-cfg"
    tpl_dir.mkdir(mode=0o755)
    base_ttl = (ROOT_DIR / "config" / "config.ttl").read_text(encoding="utf-8")
    tpl_ttl = (
        base_ttl.replace('fuseki:name "default"', 'fuseki:name "${DATASET_NAME}"')
        .replace('"/fuseki/data/default"', '"/fuseki/data/${DATASET_NAME}"')
        .replace('"/fuseki/data/default-lucene"', '"/fuseki/data/${DATASET_NAME}-lucene"')
    )
    (tpl_dir / "config.ttl").write_text(tpl_ttl, encoding="utf-8")
    shutil.copy(ROOT_DIR / "config" / "shiro.ini", tpl_dir / "shiro.ini")
    shutil.copy(ROOT_DIR / "config" / "log4j2.xml", tpl_dir / "log4j2.xml")
    tpl_dir.chmod(0o755)
    for f in tpl_dir.iterdir():
        f.chmod(0o644)

    cname2 = f"pgfuseki-it-ds2-{suffix}"
    vname2 = f"pgfuseki-it-ds2-data-{suffix}"
    port2 = find_free_port(DEFAULT_HOST, 3060)
    run_cmd([runtime, "volume", "create", *labels, vname2], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname2,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "DATASET_NAME=custom_tpl",
                "-p",
                f"{port2}:3030",
                "-v",
                f"{tpl_dir}:/fuseki/config:ro",
                "-v",
                f"{vname2}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, port2, timeout=45.0) is not None

        qs = urllib.parse.urlencode({"query": "SELECT * WHERE {} LIMIT 1"})
        tpl_ok = http_request(DEFAULT_HOST, port2, "GET", f"/custom_tpl/query?{qs}", auth=RO_USER_AUTH)
        tpl_old = http_request(DEFAULT_HOST, port2, "GET", f"/default/query?{qs}", auth=ADMIN_AUTH)
        assert tpl_ok is not None and tpl_ok.status == 200
        assert tpl_old is not None and tpl_old.status == 404
    finally:
        teardown_ephemeral(runtime, container=cname2, volume=vname2)

    # 4. Warning mode: custom mounted config.ttl with fixed name + DATASET_NAME override logs clear warning
    fixed_dir = tmp_path / "fixed-cfg"
    fixed_dir.mkdir(mode=0o755)
    fixed_ttl = (
        base_ttl.replace('fuseki:name "default"', 'fuseki:name "fixed_ds"')
        .replace('"/fuseki/data/default"', '"/fuseki/data/fixed_ds"')
        .replace('"/fuseki/data/default-lucene"', '"/fuseki/data/fixed_ds-lucene"')
    )
    (fixed_dir / "config.ttl").write_text(fixed_ttl, encoding="utf-8")
    shutil.copy(ROOT_DIR / "config" / "shiro.ini", fixed_dir / "shiro.ini")
    shutil.copy(ROOT_DIR / "config" / "log4j2.xml", fixed_dir / "log4j2.xml")
    fixed_dir.chmod(0o755)
    for f in fixed_dir.iterdir():
        f.chmod(0o644)

    cname3 = f"pgfuseki-it-ds3-{suffix}"
    vname3 = f"pgfuseki-it-ds3-data-{suffix}"
    port3 = find_free_port(DEFAULT_HOST, 3070)
    run_cmd([runtime, "volume", "create", *labels, vname3], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname3,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "DATASET_NAME=ignored_name",
                "-p",
                f"{port3}:3030",
                "-v",
                f"{fixed_dir}:/fuseki/config:ro",
                "-v",
                f"{vname3}:/fuseki/data",
                test_image,
            ],
            capture=True,
        )
        assert wait_for_healthy(DEFAULT_HOST, port3, timeout=45.0) is not None

        qs = urllib.parse.urlencode({"query": "SELECT * WHERE {} LIMIT 1"})
        fixed_ok = http_request(DEFAULT_HOST, port3, "GET", f"/fixed_ds/query?{qs}", auth=RO_USER_AUTH)
        ignored_404 = http_request(DEFAULT_HOST, port3, "GET", f"/ignored_name/query?{qs}", auth=ADMIN_AUTH)
        assert fixed_ok is not None and fixed_ok.status == 200
        assert ignored_404 is not None and ignored_404.status == 404

        logs_res = run_cmd([runtime, "logs", cname3], capture=True)
        assert "WARNING: DATASET_NAME='ignored_name' ignored" in (logs_res.stdout + logs_res.stderr)
    finally:
        teardown_ephemeral(runtime, container=cname3, volume=vname3)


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


# ── Tier 5: Transport Security (Mode A Native TLS, Mode B DMZ Proxy, Mode C DMZ End-to-End mTLS) ──


def _generate_ephemeral_pki(base_dir: Path, *, server_dns_names: tuple[str, ...]) -> dict[str, Path]:
    """Generate an ephemeral Root CA, server cert (PEM + PKCS12), proxy cert, and mTLS client cert."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    base_dir.mkdir(parents=True, exist_ok=True)
    base_dir.chmod(0o755)
    now = datetime.now(UTC)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pgfuseki-it-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    def _issue_leaf(cn: str, *, dns_names: tuple[str, ...], client_auth: bool = False) -> tuple[Any, Any]:
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .issuer_name(ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        )
        san_entries: list[x509.GeneralName] = [
            x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
            *[x509.DNSName(name) for name in dns_names],
        ]
        builder = builder.add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        builder = builder.add_extension(
            x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False
        )
        ekus = [ExtendedKeyUsageOID.CLIENT_AUTH] if client_auth else [ExtendedKeyUsageOID.SERVER_AUTH]
        builder = builder.add_extension(x509.ExtendedKeyUsage(ekus), critical=False)
        return leaf_key, builder.sign(ca_key, hashes.SHA256())

    srv_key, srv_cert = _issue_leaf("pgfuseki-server", dns_names=("localhost", *server_dns_names))
    proxy_key, proxy_cert = _issue_leaf("caddy-edge", dns_names=("localhost",))
    cli_key, cli_cert = _issue_leaf("caddy-mtls-client", dns_names=("caddy",), client_auth=True)

    def _write_readable(path: Path, data: bytes) -> Path:
        path.write_bytes(data)
        path.chmod(0o644)
        return path

    ca_crt_path = _write_readable(base_dir / "ca.crt", ca_cert.public_bytes(serialization.Encoding.PEM))
    srv_crt_path = _write_readable(base_dir / "server.crt", srv_cert.public_bytes(serialization.Encoding.PEM))
    srv_key_path = _write_readable(
        base_dir / "server.key",
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    ks_password = "it-p12-pass&<1>"
    p12_bytes = pkcs12.serialize_key_and_certificates(
        name=b"fuseki",
        key=srv_key,
        cert=srv_cert,
        cas=[ca_cert],
        encryption_algorithm=serialization.BestAvailableEncryption(ks_password.encode("utf-8")),
    )
    p12_path = _write_readable(base_dir / "server.p12", p12_bytes)
    p12_pass_path = _write_readable(base_dir / "server.p12.pass", f"{ks_password}\n".encode())

    proxy_crt_path = _write_readable(base_dir / "proxy.crt", proxy_cert.public_bytes(serialization.Encoding.PEM))
    proxy_key_path = _write_readable(
        base_dir / "proxy.key",
        proxy_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    cli_crt_path = _write_readable(base_dir / "client.crt", cli_cert.public_bytes(serialization.Encoding.PEM))
    cli_key_path = _write_readable(
        base_dir / "client.key",
        cli_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )

    return {
        "ca_crt": ca_crt_path,
        "srv_crt": srv_crt_path,
        "srv_key": srv_key_path,
        "p12": p12_path,
        "p12_pass": p12_pass_path,
        "proxy_crt": proxy_crt_path,
        "proxy_key": proxy_key_path,
        "cli_crt": cli_crt_path,
        "cli_key": cli_key_path,
    }


def _https_request(
    base_url: str,
    method: str,
    path: str,
    *,
    ca_bundle: Path,
    auth: tuple[str, str] | None = None,
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str]:
    req_headers = dict(headers or {})
    if auth is not None:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode("ascii")
        req_headers["Authorization"] = f"Basic {token}"
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(  # noqa: S310
        f"{base_url.rstrip('/')}{path}", data=data, headers=req_headers, method=method
    )
    ctx = ssl.create_default_context(cafile=str(ca_bundle))
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def _wait_for_https_ping(base_url: str, ca_bundle: Path, *, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    last_err = "no response"
    while time.monotonic() < deadline:
        try:
            status, _ = _https_request(base_url, "GET", "/$/ping", ca_bundle=ca_bundle, timeout=3.0)
            if status == 200:
                return
            last_err = f"HTTP {status}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.4)
    pytest.fail(f"HTTPS endpoint {base_url}/$/ping did not become healthy within {timeout}s ({last_err})")


def _verify_https_api_rbac_and_backup_surface(
    base_url: str,
    ca_bundle: Path,
    backup_dir: Path,
    *,
    marker_term: str,
) -> None:
    """Exercise full interactive Fuseki API + Shiro RBAC + streaming HTTPS backup over a TLS/proxy topology."""
    # 1. Unauthenticated /$/ping succeeds; protected endpoints reject anonymous with 401.
    st_ping, _ = _https_request(base_url, "GET", "/$/ping", ca_bundle=ca_bundle)
    assert st_ping == 200
    st_anon, _ = _https_request(base_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=ca_bundle)
    assert st_anon == 401

    # 2. Verify real CA verification: connecting WITHOUT ca_bundle must fail TLS verification!
    with pytest.raises((urllib.error.URLError, ssl.SSLError)):
        urllib.request.urlopen(f"{base_url}/$/ping", timeout=5.0)  # noqa: S310

    # 3. Shiro RBAC: ro_user & backup_user denied on /update (403); rw_user allowed (200/204).
    update_sparql = (
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        f'INSERT DATA {{ <http://example.org/tls/{marker_term}> rdfs:label "{marker_term} secure graph term" . }}'
    )
    upd_body = urllib.parse.urlencode({"update": update_sparql})
    upd_hdr = {"Content-Type": "application/x-www-form-urlencoded"}
    st_ro = _https_request(
        base_url, "POST", "/default/update", ca_bundle=ca_bundle, auth=RO_USER_AUTH, body=upd_body, headers=upd_hdr
    )[0]
    st_bk = _https_request(
        base_url, "POST", "/default/update", ca_bundle=ca_bundle, auth=BACKUP_USER_AUTH, body=upd_body, headers=upd_hdr
    )[0]
    st_rw = _https_request(
        base_url, "POST", "/default/update", ca_bundle=ca_bundle, auth=RW_USER_AUTH, body=upd_body, headers=upd_hdr
    )[0]
    assert st_ro == 403
    assert st_bk == 403
    assert st_rw in {200, 204}

    # 4. SPARQL Query + Lucene fulltext search works through TLS/proxy (ro_user allowed, backup_user denied).
    q_lucene = urllib.parse.urlencode(
        {"query": f'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE {{ ?s text:query "{marker_term}" }}'}
    )
    st_bk_q, _ = _https_request(
        base_url, "GET", f"/default/query?{q_lucene}", ca_bundle=ca_bundle, auth=BACKUP_USER_AUTH
    )
    assert st_bk_q == 403
    st_q, body_q = _https_request(
        base_url,
        "GET",
        f"/default/query?{q_lucene}",
        ca_bundle=ca_bundle,
        auth=RO_USER_AUTH,
        headers={"Accept": "application/sparql-results+json"},
    )
    assert st_q == 200
    assert [r["s"]["value"] for r in json.loads(body_q)["results"]["bindings"]] == [
        f"http://example.org/tls/{marker_term}"
    ]

    # 5. GSP read + SHACL validation over TLS/proxy.
    st_gsp, body_gsp = _https_request(
        base_url,
        "GET",
        "/default/get",
        ca_bundle=ca_bundle,
        auth=BACKUP_USER_AUTH,
        headers={"Accept": "application/n-quads"},
    )
    assert st_gsp == 200 and f"http://example.org/tls/{marker_term}" in body_gsp

    shacl_shape = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "[] a sh:NodeShape ; sh:targetSubjectsOf rdfs:label ; sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .\n"
    )
    st_shacl, body_shacl = _https_request(
        base_url,
        "POST",
        "/default/shacl?graph=default",
        ca_bundle=ca_bundle,
        auth=RO_USER_AUTH,
        body=shacl_shape,
        headers={"Content-Type": "text/turtle", "Accept": "text/turtle"},
    )
    assert st_shacl == 200 and "sh:conforms" in body_shacl

    # 6. Admin endpoint enforces admin role.
    assert _https_request(base_url, "GET", "/$/server", ca_bundle=ca_bundle, auth=RW_USER_AUTH)[0] == 403
    assert _https_request(base_url, "GET", "/$/server", ca_bundle=ca_bundle, auth=ADMIN_AUTH)[0] == 200

    # 7. Streaming HTTPS backup using dedicated backup_user + CA bundle verification.
    cfg = BackupConfig(
        source=FusekiSourceConfig(
            mode="http-stream",
            url=base_url,
            datasets=("default",),
            username=BACKUP_USER_AUTH[0],
            password=SecretRef("direct", BACKUP_USER_AUTH[1]),
            verify_tls=True,
            ca_bundle=ca_bundle,
        ),
        target=FilesystemTargetConfig(path=backup_dir, prefix=marker_term),
    )
    results = run_backup(cfg)
    assert len(results) == 1 and results[0].manifest.quad_count >= 1
    assert verify_backup(cfg, manifest_key=results[0].manifest_key).stats.plaintext_bytes > 0


@pytest.mark.capability("tls_native_https")
def test_mode_a_native_tls_pkcs12_pem_healthcheck_and_guards(runtime: str, test_image: str, tmp_path: Path) -> None:
    """Mode A: Direct native Jetty HTTPS (:8443) with PKCS12 + PEM certs, closed :3030, and fail-closed guards."""
    pki = _generate_ephemeral_pki(tmp_path / "pki", server_dns_names=("pgfuseki",))
    labels = ephemeral_label_args()
    suffix = uuid.uuid4().hex[:8]

    # 1. Fail-closed startup guard: ENABLE_TLS=true without cert/keystore exits non-zero cleanly.
    bad_run = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *labels,
            "-e",
            "ALLOW_DEFAULT_CREDENTIALS=true",
            "-e",
            "ENABLE_TLS=true",
            test_image,
        ],
        check=False,
        capture=True,
    )
    assert bad_run.returncode != 0
    assert "ENABLE_TLS=true requires" in (bad_run.stdout + bad_run.stderr)

    # 2. Native HTTPS using PKCS12 keystore + password file (with XML special chars &<1>!).
    cname_p12 = f"pgfuseki-it-tls-p12-{suffix}"
    https_port = find_free_port(DEFAULT_HOST, 8450)
    http_port = find_free_port(DEFAULT_HOST, 3150)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname_p12,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "ENABLE_TLS=true",
                "-e",
                "TLS_KEYSTORE_PATH=/fuseki/tls/server.p12",
                "-e",
                "TLS_KEYSTORE_PASSWORD_FILE=/fuseki/tls/server.p12.pass",
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                "-p",
                f"127.0.0.1:{https_port}:8443",
                "-p",
                f"127.0.0.1:{http_port}:3030",
                test_image,
            ],
            capture=True,
        )
        base_url = f"https://127.0.0.1:{https_port}"
        _wait_for_https_ping(base_url, pki["ca_crt"])

        # Plaintext :3030 must be closed (no accidental cleartext fallback when ENABLE_TLS=true).
        assert http_request(DEFAULT_HOST, http_port, "GET", "/$/ping", timeout=2.0) is None

        # TLS HEALTHCHECK command inside the container must succeed!
        hc = run_cmd(
            [
                runtime,
                "exec",
                cname_p12,
                "sh",
                "-c",
                'curl -fsSk "https://127.0.0.1:${TLS_PORT:-8443}/$/ping"',
            ],
            capture=True,
        )
        assert hc.returncode == 0

        _verify_https_api_rbac_and_backup_surface(base_url, pki["ca_crt"], tmp_path / "bk-p12", marker_term="modeap12")
    finally:
        teardown_ephemeral(runtime, container=cname_p12)

    # 3. Native HTTPS using PEM cert + key (ephemeral PKCS12 assembled on /fuseki/run tmpfs under --read-only!).
    cname_pem = f"pgfuseki-it-tls-pem-{suffix}"
    pem_port = find_free_port(DEFAULT_HOST, 8460)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname_pem,
                *labels,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "ENABLE_TLS=true",
                "-e",
                "TLS_CERT_PATH=/fuseki/tls/server.crt",
                "-e",
                "TLS_KEY_PATH=/fuseki/tls/server.key",
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                "-p",
                f"127.0.0.1:{pem_port}:8443",
                test_image,
            ],
            capture=True,
        )
        pem_url = f"https://127.0.0.1:{pem_port}"
        _wait_for_https_ping(pem_url, pki["ca_crt"])
        _verify_https_api_rbac_and_backup_surface(pem_url, pki["ca_crt"], tmp_path / "bk-pem", marker_term="modeapem")
    finally:
        teardown_ephemeral(runtime, container=cname_pem)


@pytest.mark.capability("dmz_proxy_https_to_http")
def test_mode_b_dmz_caddy_https_to_http_full_surface(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Mode B: Caddy HTTPS edge proxy -> --internal DMZ Fuseki HTTP (:3030) with TRUST_PROXY_HEADERS=true."""
    suffix = uuid.uuid4().hex[:8]
    edge_net = f"pgfuseki-it-edgeb-{suffix}"
    dmz_net = f"pgfuseki-it-dmzb-{suffix}"
    fuseki_cname = f"pgfuseki-it-dmzb-db-{suffix}"
    caddy_cname = f"pgfuseki-it-dmzb-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8470)
    labels = ephemeral_label_args()

    pki = _generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy http://{fuseki_cname}:3030
}}
""",
        encoding="utf-8",
    )
    caddyfile.chmod(0o644)

    run_cmd([runtime, "network", "create", *labels, edge_net], capture=True)
    run_cmd([runtime, "network", "create", "--internal", *labels, dmz_net], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                fuseki_cname,
                *labels,
                "--network",
                dmz_net,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "TRUST_PROXY_HEADERS=true",
                test_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                caddy_cname,
                *labels,
                "--network",
                edge_net,
                "-p",
                f"127.0.0.1:{proxy_port}:8443",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        inspected = json.loads(run_cmd([runtime, "inspect", fuseki_cname], capture=True).stdout)[0]
        assert all(v is None for v in (inspected.get("NetworkSettings", {}).get("Ports") or {}).values())

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        _wait_for_https_ping(proxy_url, pki["ca_crt"])
        _verify_https_api_rbac_and_backup_surface(
            proxy_url, pki["ca_crt"], tmp_path / "bk-modeb", marker_term="modebdmz"
        )
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)


@pytest.mark.capability("dmz_proxy_end_to_end_mtls")
def test_mode_c_dmz_caddy_end_to_end_mtls_full_surface(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Mode C: Caddy HTTPS edge -> --internal DMZ Fuseki HTTPS/mTLS (:8443, TLS_CLIENT_AUTH=need) + rogue rejection."""
    suffix = uuid.uuid4().hex[:8]
    edge_net = f"pgfuseki-it-edgec-{suffix}"
    dmz_net = f"pgfuseki-it-dmzc-{suffix}"
    fuseki_cname = f"pgfuseki-it-dmzc-db-{suffix}"
    caddy_cname = f"pgfuseki-it-dmzc-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8480)
    labels = ephemeral_label_args()

    pki = _generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy https://{fuseki_cname}:8443 {{
        transport http {{
            tls_trust_pool file /etc/caddy/certs/ca.crt
            tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    caddyfile.chmod(0o644)

    run_cmd([runtime, "network", "create", *labels, edge_net], capture=True)
    run_cmd([runtime, "network", "create", "--internal", *labels, dmz_net], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                fuseki_cname,
                *labels,
                "--network",
                dmz_net,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "ENABLE_TLS=true",
                "-e",
                "TLS_CERT_PATH=/fuseki/tls/server.crt",
                "-e",
                "TLS_KEY_PATH=/fuseki/tls/server.key",
                "-e",
                "TLS_CLIENT_AUTH=need",
                "-e",
                "TLS_CLIENT_CA_PATH=/fuseki/tls/ca.crt",
                "-e",
                "TLS_HEALTHCHECK_CERT_PATH=/fuseki/tls/client.crt",
                "-e",
                "TLS_HEALTHCHECK_KEY_PATH=/fuseki/tls/client.key",
                "-e",
                "TRUST_PROXY_HEADERS=true",
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                test_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                caddy_cname,
                *labels,
                "--network",
                edge_net,
                "-p",
                f"127.0.0.1:{proxy_port}:8443",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        _wait_for_https_ping(proxy_url, pki["ca_crt"])

        # 1. Rogue DMZ client WITHOUT a client certificate must be rejected by Jetty mTLS!
        rogue = run_cmd(
            [
                runtime,
                "exec",
                fuseki_cname,
                "curl",
                "-fsSk",
                "--max-time",
                "5",
                "https://127.0.0.1:8443/$/ping",
            ],
            check=False,
            capture=True,
        )
        assert rogue.returncode != 0, "mTLS NeedClientAuth must reject clients without a valid client certificate"

        # 2. Loopback mTLS HEALTHCHECK WITH client cert succeeds!
        mtls_hc = run_cmd(
            [
                runtime,
                "exec",
                fuseki_cname,
                "curl",
                "-fsSk",
                "--cert",
                "/fuseki/tls/client.crt",
                "--key",
                "/fuseki/tls/client.key",
                "https://127.0.0.1:8443/$/ping",
            ],
            capture=True,
        )
        assert mtls_hc.returncode == 0

        # 3. Full SPARQL/Lucene/GSP/SHACL/RBAC + streaming HTTPS backup through Caddy mTLS!
        _verify_https_api_rbac_and_backup_surface(
            proxy_url, pki["ca_crt"], tmp_path / "bk-modec", marker_term="modecmtls"
        )
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)


# ── Tier 6: Enterprise Identity in Apache Shiro 2.2.1 (JWT/JWKS + Proxy Headers) ──


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _generate_rsa_jwks_and_signer(jwks_path: Path, *, kid: str = "entra-key-1"):
    """Generate an ephemeral RSA-2048 keypair, write JWKS JSON, and return an RS256 JWT signer."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()

    def _int_b64(val: int) -> str:
        length = (val.bit_length() + 7) // 8
        return _b64url(val.to_bytes(length, "big"))

    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _int_b64(pub_nums.n),
                "e": _int_b64(pub_nums.e),
            }
        ]
    }
    jwks_path.parent.mkdir(parents=True, exist_ok=True)
    jwks_path.parent.chmod(0o755)
    jwks_path.write_text(json.dumps(jwks), encoding="utf-8")
    jwks_path.chmod(0o644)

    def _sign(claims: dict[str, Any], *, alg: str = "RS256", tamper_sig: bool = False) -> str:
        hdr = _b64url(json.dumps({"alg": alg, "typ": "JWT", "kid": kid}).encode("utf-8"))
        body = _b64url(json.dumps(claims).encode("utf-8"))
        signing_input = f"{hdr}.{body}".encode("ascii")
        if alg == "none":
            return f"{hdr}.{body}."
        sig = bytearray(priv.sign(signing_input, padding.PKCS1v15(), hashes.SHA256()))
        if tamper_sig:
            sig[0] ^= 0xFF
        return f"{hdr}.{body}.{_b64url(bytes(sig))}"

    return _sign


@pytest.mark.capability("enterprise_jwt_shiro_rbac")
def test_enterprise_jwt_shiro_rbac_and_adversarial_tokens_behind_caddy(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Verify RS256 JWT + JWKS dynamic group-to-role RBAC, hybrid Basic Auth, and adversarial 401/403 behind Caddy."""
    suffix = uuid.uuid4().hex[:8]
    edge_net = f"pgfuseki-it-edgejwt-{suffix}"
    dmz_net = f"pgfuseki-it-dmzjwt-{suffix}"
    fuseki_cname = f"pgfuseki-it-jwt-db-{suffix}"
    caddy_cname = f"pgfuseki-it-jwt-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8490)
    labels = ephemeral_label_args()

    pki = _generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    jwks_dir = tmp_path / "jwks"
    sign_jwt = _generate_rsa_jwks_and_signer(jwks_dir / "jwks.json")

    issuer = "https://login.microsoftonline.com/test-tenant-id/v2.0"
    audience = "api://pgfuseki-test"

    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy http://{fuseki_cname}:3030
}}
""",
        encoding="utf-8",
    )
    caddyfile.chmod(0o644)

    run_cmd([runtime, "network", "create", *labels, edge_net], capture=True)
    run_cmd([runtime, "network", "create", "--internal", *labels, dmz_net], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                fuseki_cname,
                *labels,
                "--network",
                dmz_net,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "TRUST_PROXY_HEADERS=true",
                "-e",
                "AUTH_MODE=jwt+basic",
                "-e",
                "JWT_JWKS_URL=file:///fuseki/jwks/jwks.json",
                "-e",
                f"JWT_ISSUER={issuer}",
                "-e",
                f"JWT_AUDIENCE={audience}",
                "-e",
                "JWT_GROUPS_CLAIM=roles",
                "-e",
                "AUTH_ROLE_MAP_ADMIN=Fuseki.Admin",
                "-e",
                "AUTH_ROLE_MAP_WRITE=Fuseki.Write",
                "-e",
                "AUTH_ROLE_MAP_READ=Fuseki.Read",
                "-e",
                "AUTH_ROLE_MAP_BACKUP=Fuseki.Backup",
                "-v",
                f"{jwks_dir}:/fuseki/jwks:ro",
                test_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                caddy_cname,
                *labels,
                "--network",
                edge_net,
                "-p",
                f"127.0.0.1:{proxy_port}:8443",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        _wait_for_https_ping(proxy_url, pki["ca_crt"])

        now_ts = int(time.time())

        def _bearer(sub: str, roles: list[str], **extra: Any) -> dict[str, str]:
            claims = {
                "sub": sub,
                "iss": extra.pop("iss", issuer),
                "aud": extra.pop("aud", audience),
                "exp": extra.pop("exp", now_ts + 300),
                "nbf": extra.pop("nbf", now_ts - 10),
                "roles": roles,
            }
            return {"Authorization": f"Bearer {sign_jwt(claims, **extra)}"}

        # 1. Legitimate dynamic users (none exist in shiro.ini!).
        assert (
            _https_request(
                proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=_bearer("alice", ["Fuseki.Admin"])
            )[0]
            == 200
        )
        assert (
            _https_request(
                proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=_bearer("bob", ["Fuseki.Write"])
            )[0]
            == 403
        )
        upd = urllib.parse.urlencode({"update": 'INSERT DATA { <http://ex/jwt> <http://ex/p> "ok" . }'})
        upd_hdr = {"Content-Type": "application/x-www-form-urlencoded"}
        assert _https_request(
            proxy_url,
            "POST",
            "/default/update",
            ca_bundle=pki["ca_crt"],
            body=upd,
            headers=upd_hdr | _bearer("bob", ["Fuseki.Write"]),
        )[0] in {200, 204}
        assert (
            _https_request(
                proxy_url,
                "POST",
                "/default/update",
                ca_bundle=pki["ca_crt"],
                body=upd,
                headers=upd_hdr | _bearer("carol", ["Fuseki.Read"]),
            )[0]
            == 403
        )
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("carol", ["Fuseki.Read"]),
            )[0]
            == 200
        )
        assert (
            _https_request(
                proxy_url, "GET", "/default/get", ca_bundle=pki["ca_crt"], headers=_bearer("svc-bk", ["Fuseki.Backup"])
            )[0]
            == 200
        )
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("svc-bk", ["Fuseki.Backup"]),
            )[0]
            == 403
        )

        # 2. Hybrid mode: local backup_user Basic Auth works on /default/get and is denied on /default/query.
        assert (
            _https_request(proxy_url, "GET", "/default/get", ca_bundle=pki["ca_crt"], auth=BACKUP_USER_AUTH)[0] == 200
        )
        assert (
            _https_request(
                proxy_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=pki["ca_crt"], auth=BACKUP_USER_AUTH
            )[0]
            == 403
        )

        # 3. Adversarial / illegitimate tokens!
        # Valid user with unmapped group -> 403 Forbidden.
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("mallory", ["HR.Interns"]),
            )[0]
            == 403
        )
        # Expired JWT -> 401 Unauthorized.
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], exp=now_ts - 600),
            )[0]
            == 401
        )
        # Wrong audience -> 401 Unauthorized.
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], aud="https://graph.microsoft.com"),
            )[0]
            == 401
        )
        # Wrong issuer -> 401 Unauthorized.
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], iss="https://evil.example"),
            )[0]
            == 401
        )
        # Tampered signature -> 401 Unauthorized.
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], tamper_sig=True),
            )[0]
            == 401
        )
        # alg:none downgrade attack -> 401 Unauthorized.
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], alg="none"),
            )[0]
            == 401
        )
        # Anonymous -> 401 Unauthorized.
        assert _https_request(proxy_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=pki["ca_crt"])[0] == 401
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)


@pytest.mark.capability("enterprise_proxy_header_auth")
def test_enterprise_proxy_header_auth_mtls_and_forged_header_rejection(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Verify proxy-header auth (X-Forwarded-* & Azure EasyAuth) with mTLS, shared secret, and fail-closed guards."""
    suffix = uuid.uuid4().hex[:8]
    labels = ephemeral_label_args()

    # 1. Fail-closed startup guard: AUTH_MODE=proxy-header without mTLS/secret/explicit VLAN opt-in exits non-zero.
    bad = run_cmd(
        [runtime, "run", "--rm", *labels, "-e", "AUTH_MODE=proxy-header", test_image],
        check=False,
        capture=True,
    )
    assert bad.returncode != 0
    assert "ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true" in (bad.stdout + bad.stderr)

    # 2. Mode C mTLS + shared secret + EasyAuth & X-Forwarded-User/Groups behind Caddy!
    edge_net = f"pgfuseki-it-edgeph-{suffix}"
    dmz_net = f"pgfuseki-it-dmzph-{suffix}"
    fuseki_cname = f"pgfuseki-it-ph-db-{suffix}"
    caddy_cname = f"pgfuseki-it-ph-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8500)

    pki = _generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    secret_file = pki["ca_crt"].parent / "proxy.secret"
    secret_file.write_text("dmz-shared-secret-value\n", encoding="utf-8")
    secret_file.chmod(0o644)

    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy https://{fuseki_cname}:8443 {{
        transport http {{
            tls_trust_pool file /etc/caddy/certs/ca.crt
            tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    caddyfile.chmod(0o644)

    run_cmd([runtime, "network", "create", *labels, edge_net], capture=True)
    run_cmd([runtime, "network", "create", "--internal", *labels, dmz_net], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                fuseki_cname,
                *labels,
                "--network",
                dmz_net,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ENABLE_TLS=true",
                "-e",
                "TLS_CERT_PATH=/fuseki/tls/server.crt",
                "-e",
                "TLS_KEY_PATH=/fuseki/tls/server.key",
                "-e",
                "TLS_CLIENT_AUTH=need",
                "-e",
                "TLS_CLIENT_CA_PATH=/fuseki/tls/ca.crt",
                "-e",
                "TRUST_PROXY_HEADERS=true",
                "-e",
                "AUTH_MODE=proxy-header",
                "-e",
                "PROXY_AUTH_SHARED_SECRET_FILE=/fuseki/tls/proxy.secret",
                "-e",
                "AUTH_ROLE_MAP_ADMIN=Fuseki.Admin",
                "-e",
                "AUTH_ROLE_MAP_READ=Fuseki.Read",
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                test_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                caddy_cname,
                *labels,
                "--network",
                edge_net,
                "-p",
                f"127.0.0.1:{proxy_port}:8443",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        _wait_for_https_ping(proxy_url, pki["ca_crt"])

        # Forged identity headers WITHOUT valid shared secret -> 401 Unauthorized!
        forged_hdr = {"X-Forwarded-User": "attacker", "X-Forwarded-Groups": "Fuseki.Admin"}
        assert _https_request(proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=forged_hdr)[0] == 401

        # Valid mTLS + shared secret + X-Forwarded-User/Groups -> dynamic RBAC enforced!
        sec_hdr = {"X-Proxy-Auth-Secret": "dmz-shared-secret-value"}
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-Forwarded-User": "carol", "X-Forwarded-Groups": "Fuseki.Read"},
            )[0]
            == 200
        )
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/$/server",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-Forwarded-User": "carol", "X-Forwarded-Groups": "Fuseki.Read"},
            )[0]
            == 403
        )
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-Forwarded-User": "mallory", "X-Forwarded-Groups": "Unmapped"},
            )[0]
            == 403
        )

        # Azure App Service / Container Apps EasyAuth X-MS-CLIENT-PRINCIPAL base64 JSON!
        easy_auth_payload = base64.b64encode(
            json.dumps(
                {
                    "auth_typ": "aad",
                    "userDetails": "alice@corp.example",
                    "claims": [{"typ": "roles", "val": "Fuseki.Admin"}],
                }
            ).encode("utf-8")
        ).decode("ascii")
        assert (
            _https_request(
                proxy_url,
                "GET",
                "/$/server",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-MS-CLIENT-PRINCIPAL": easy_auth_payload},
            )[0]
            == 200
        )
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)
