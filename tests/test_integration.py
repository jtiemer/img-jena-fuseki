"""End-to-end container integration tests (run via `uv run pytest -m integration -v`)."""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.parse
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from perfectly_good_fuseki.auth import format_shiro_user_entry
from perfectly_good_fuseki.common import DEFAULT_HOST, find_repo_root, run_cmd
from perfectly_good_fuseki.container import find_free_port
from perfectly_good_fuseki.http_client import FusekiResponse, http_request, ping_fuseki, wait_for_healthy

if TYPE_CHECKING:
    from conftest import FusekiInstance

ROOT_DIR = find_repo_root()
ADMIN_AUTH = ("admin", "change-me")
READER_AUTH = ("reader", "change-me")

pytestmark = pytest.mark.integration


def _sparql_query(
    inst: FusekiInstance,
    sparql: str,
    *,
    auth: tuple[str, str] | None = ADMIN_AUTH,
) -> FusekiResponse:
    qs = urllib.parse.urlencode({"query": sparql})
    resp = http_request(
        inst.host,
        inst.port,
        "GET",
        f"/default/query?{qs}",
        headers={"Accept": "application/sparql-results+json"},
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


# ── Tier 1: OCI Image Contract ────────────────────────────────────────────────


@pytest.mark.capability("oci_contract")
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

    probe = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            "--read-only",
            "--entrypoint",
            "sh",
            test_image,
            "-c",
            "set -eu; "
            'test "$(id -u)" = "10001"; '
            'test "$(id -g)" = "10001"; '
            "/custom-jre/bin/java -version 2>&1; "
            "tdb2.tdbquery --version 2>&1; "
            'bad=$(find /fuseki -type f \\( -name "*.bat" -o -name "*.cmd" -o -name "*.exe" \\)); '
            'test -z "$bad"',
        ],
        capture=True,
    )
    assert "Jena" in probe.stdout


# ── Tier 2 & 3: Live Fuseki Runtime, Security, RDF, Lucene, SHACL, GSP ───────


@pytest.mark.capability("health_ping")
def test_health_ping_unauthenticated(fuseki_instance: FusekiInstance) -> None:
    stamp = ping_fuseki(fuseki_instance.host, fuseki_instance.port)
    assert stamp is not None and "T" in stamp


@pytest.mark.capability("sparql_query_update")
@pytest.mark.capability("graph_isolation")
def test_sparql_update_and_graph_isolation(fuseki_instance: FusekiInstance) -> None:
    upd = _sparql_update(
        fuseki_instance,
        """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        INSERT DATA {
          <http://example.org/test/item1> rdfs:label "fuseki integration test item" ;
                                          rdfs:comment "detailed description for text_long index" .
          GRAPH <http://example.org/namedgraph> {
            <http://example.org/test/item2> rdfs:label "named graph test item" .
          }
        }
        """,
    )
    assert upd.status in {200, 204}

    default_resp = _sparql_query(
        fuseki_instance,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> SELECT ?label WHERE { ?s rdfs:label ?label }",
    )
    assert default_resp.status == 200
    default_labels = [b["label"]["value"] for b in default_resp.json()["results"]["bindings"]]
    assert "fuseki integration test item" in default_labels
    assert "named graph test item" not in default_labels

    named_resp = _sparql_query(
        fuseki_instance,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { GRAPH <http://example.org/namedgraph> { ?s rdfs:label ?label } }",
    )
    assert named_resp.status == 200
    named_labels = [b["label"]["value"] for b in named_resp.json()["results"]["bindings"]]
    assert named_labels == ["named graph test item"]


@pytest.mark.capability("lucene_fulltext")
def test_lucene_fulltext_text_and_text_long(fuseki_instance: FusekiInstance) -> None:
    resp_short = _sparql_query(
        fuseki_instance,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s ?label WHERE { (?s ?score ?label) text:query (rdfs:label "integration") . }
        """,
    )
    assert resp_short.status == 200
    assert any("integration" in b["label"]["value"] for b in resp_short.json()["results"]["bindings"])

    resp_long = _sparql_query(
        fuseki_instance,
        """
        PREFIX text: <http://jena.apache.org/text#>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT ?s ?comment WHERE { (?s ?score ?comment) text:query (rdfs:comment "text_long") . }
        """,
    )
    assert resp_long.status == 200
    assert any("text_long" in b["comment"]["value"] for b in resp_long.json()["results"]["bindings"])


@pytest.mark.capability("gsp_read_write")
def test_gsp_default_and_named_graph(fuseki_instance: FusekiInstance) -> None:
    default_body = (
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        '<http://example.org/test/gsp-default> rdfs:label "gsp default item" .\n'
    )
    post_resp = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "POST",
        "/default/data?default",
        body=default_body,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert post_resp is not None and 200 <= post_resp.status < 300

    get_resp = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "GET",
        "/default/data?default",
        headers={"Accept": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert get_resp is not None and get_resp.status == 200 and "gsp default item" in get_resp.body

    named_body = (
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        '<http://example.org/test/gsp-named> rdfs:label "gsp named item" .\n'
    )
    put_resp = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "PUT",
        "/default/data?graph=http://example.org/gsp-namedgraph",
        body=named_body,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert put_resp is not None and 200 <= put_resp.status < 300

    get_named = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "GET",
        "/default/data?graph=http://example.org/gsp-namedgraph",
        headers={"Accept": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert get_named is not None and get_named.status == 200 and "gsp named item" in get_named.body


@pytest.mark.capability("shacl_validation")
def test_shacl_conforming_and_violating(fuseki_instance: FusekiInstance) -> None:
    valid_shape = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:LabelShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .\n"
    )
    ok_resp = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "POST",
        "/default/shacl?graph=default",
        body=valid_shape,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert ok_resp is not None and ok_resp.status == 200 and "sh:conforms" in ok_resp.body and "true" in ok_resp.body

    invalid_shape = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix foaf: <http://xmlns.com/foaf/0.1/> .\n"
        "@prefix ex: <http://example.org/test/> .\n"
        "ex:NameShape a sh:NodeShape ; sh:targetNode ex:item1 ; "
        "sh:property [ sh:path foaf:name ; sh:minCount 1 ] .\n"
    )
    bad_resp = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "POST",
        "/default/shacl?graph=default",
        body=invalid_shape,
        headers={"Content-Type": "text/turtle"},
        auth=ADMIN_AUTH,
    )
    assert bad_resp is not None and bad_resp.status == 200
    assert "false" in bad_resp.body and "foaf:name" in bad_resp.body


@pytest.mark.capability("shiro_rbac")
def test_shiro_rbac_enforcement(fuseki_instance: FusekiInstance) -> None:
    # Anonymous rejected with 401
    assert _sparql_query(fuseki_instance, "SELECT * WHERE {} LIMIT 1", auth=None).status == 401
    anon_srv = http_request(fuseki_instance.host, fuseki_instance.port, "GET", "/$/server")
    assert anon_srv is not None and anon_srv.status == 401

    # Reader allowed on query, /get (read-only GSP), and /shacl
    assert _sparql_query(fuseki_instance, "SELECT * WHERE {} LIMIT 1", auth=READER_AUTH).status == 200
    reader_get = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "GET",
        "/default/get?default",
        headers={"Accept": "text/turtle"},
        auth=READER_AUTH,
    )
    assert reader_get is not None and reader_get.status == 200
    reader_get_post = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "POST",
        "/default/get?default",
        body='<http://example.org/x> <http://example.org/p> "no" .\n',
        headers={"Content-Type": "text/turtle"},
        auth=READER_AUTH,
    )
    assert reader_get_post is not None and reader_get_post.status == 405

    reader_shacl = http_request(
        fuseki_instance.host,
        fuseki_instance.port,
        "POST",
        "/default/shacl?graph=default",
        body="@prefix sh: <http://www.w3.org/ns/shacl#> . [] a sh:NodeShape .",
        headers={"Content-Type": "text/turtle"},
        auth=READER_AUTH,
    )
    assert reader_shacl is not None and reader_shacl.status == 200

    # Reader denied (403) on update, GSP write/delete, and admin endpoints
    assert (
        _sparql_update(
            fuseki_instance,
            'INSERT DATA { <http://example.org/forbid> <http://example.org/p> "no" . }',
            auth=READER_AUTH,
        ).status
        == 403
    )
    for method in ("POST", "DELETE"):
        resp = http_request(
            fuseki_instance.host,
            fuseki_instance.port,
            method,
            "/default/data?default",
            body='<http://example.org/x> <http://example.org/p> "no" .\n' if method == "POST" else None,
            headers={"Content-Type": "text/turtle"} if method == "POST" else None,
            auth=READER_AUTH,
        )
        assert resp is not None and resp.status == 403

    reader_srv = http_request(fuseki_instance.host, fuseki_instance.port, "GET", "/$/server", auth=READER_AUTH)
    assert reader_srv is not None and reader_srv.status == 403

    # Admin allowed on /$/server
    admin_srv = http_request(fuseki_instance.host, fuseki_instance.port, "GET", "/$/server", auth=ADMIN_AUTH)
    assert admin_srv is not None and admin_srv.status == 200


@pytest.mark.capability("persistence_restart")
@pytest.mark.capability("jena_cli_offline")
def test_persistence_across_restart_and_offline_tdb2_cli(fuseki_instance: FusekiInstance) -> None:
    rt = fuseki_instance.runtime
    run_cmd([rt, "stop", fuseki_instance.container], capture=True)
    run_cmd([rt, "start", fuseki_instance.container], capture=True)
    assert wait_for_healthy(fuseki_instance.host, fuseki_instance.port, timeout=45.0) is not None

    persisted = _sparql_query(
        fuseki_instance,
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        "SELECT ?label WHERE { <http://example.org/test/item1> rdfs:label ?label }",
    )
    assert persisted.status == 200 and "fuseki integration test item" in persisted.body

    # Stop server to release exclusive TDB2 JVM lock, then query volume offline via bundled Jena CLI
    run_cmd([rt, "stop", fuseki_instance.container], capture=True)
    cli_default = run_cmd(
        [
            rt,
            "run",
            "--rm",
            "--entrypoint",
            "tdb2.tdbquery",
            "-v",
            f"{fuseki_instance.volume}:/fuseki/data",
            fuseki_instance.image,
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
            "--entrypoint",
            "tdb2.tdbquery",
            "-v",
            f"{fuseki_instance.volume}:/fuseki/data",
            fuseki_instance.image,
            "--loc=/fuseki/data/default",
            "SELECT ?label WHERE { GRAPH <http://example.org/namedgraph> "
            "{ <http://example.org/test/item2> <http://www.w3.org/2000/01/rdf-schema#label> ?label } }",
        ],
        capture=True,
    )
    assert "named graph test item" in cli_named.stdout


# ── Standalone Security, Config Override & Structured Logging Probes ─────────


@pytest.mark.capability("fail_closed_defaults")
def test_fail_closed_on_shipped_default_credentials(runtime: str, test_image: str) -> None:
    res = run_cmd(
        [
            runtime,
            "run",
            "--rm",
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

    run_cmd([runtime, "volume", "create", vname], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname,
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
        run_cmd([runtime, "rm", "-f", cname], capture=True, check=False)
        run_cmd([runtime, "volume", "rm", "-f", vname], capture=True, check=False)


@pytest.mark.capability("json_logging_exceptions")
def test_console_json_encodes_java_exception_stack_traces(runtime: str, test_image: str, tmp_path: Path) -> None:
    if shutil.which("javac") is None:
        pytest.skip("javac not available on host; skipping SLF4J Java exception probe")

    probe_dir = tmp_path / "probe"
    probe_dir.mkdir(mode=0o755)
    jar_path = probe_dir / "fuseki-server.jar"
    with jar_path.open("wb") as fh:
        subprocess.run(
            [runtime, "run", "--rm", "--entrypoint", "cat", test_image, "/fuseki/app/fuseki-server.jar"],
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
    run_cmd(["javac", "--release", "17", "-cp", str(jar_path), "-d", str(probe_dir), str(java_src)], capture=True)
    jar_path.unlink()
    probe_dir.chmod(0o755)
    (probe_dir / "JsonExceptionProbe.class").chmod(0o644)

    res = run_cmd(
        [
            runtime,
            "run",
            "--rm",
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
