"""Container OCI contract, fail-closed guards, config overrides, JSON logging, and DATASET_NAME tests."""

import json
import re
import shutil
import subprocess
import urllib.parse
import uuid
from pathlib import Path

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import ADMIN_AUTH, RO_USER_AUTH, ROOT_DIR, RW_USER_AUTH
from perfectly_good_fuseki.auth import format_shiro_user_entry
from perfectly_good_fuseki.common import DEFAULT_HOST, run_cmd
from perfectly_good_fuseki.container import find_free_port
from perfectly_good_fuseki.http_client import http_request, wait_for_healthy

pytestmark = pytest.mark.integration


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
