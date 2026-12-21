"""Unit tests for the core `pgfuseki` Python dev CLI modules."""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from perfectly_good_fuseki import auth, cli, common, container, http_client, image, version


def test_shiro1_sha256_hash_roundtrip_and_shipped_defaults() -> None:
    hashed = auth.shiro1_sha256_hash("s3cr3t!", iterations=1000)
    assert hashed.startswith("$shiro1$SHA-256$1000$")
    assert auth.verify_shiro1_sha256_hash("s3cr3t!", hashed)
    assert not auth.verify_shiro1_sha256_hash("wrong", hashed)

    # Verify our helper matches the actual shipped dev hashes in config/shiro.ini [users].
    shiro_ini = (common.find_repo_root() / "config" / "shiro.ini").read_text(encoding="utf-8")
    in_users = False
    checked = 0
    for raw in shiro_ini.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_users = line == "[users]"
            continue
        if in_users and line.startswith(("admin =", "rw_user =", "ro_user =")):
            encoded = line.split("=", 1)[1].split(",", 1)[0].strip()
            assert auth.verify_shiro1_sha256_hash("change-me", encoded)
            checked += 1
    assert checked == 3


def test_format_shiro_user_entry() -> None:
    entry = auth.format_shiro_user_entry("alice", "pw", roles="admin, read", iterations=100)
    assert entry.startswith('alice = "$shiro1$SHA-256$100$')
    assert entry.endswith('", admin, read')


def test_dotenv_parsing_and_caller_override(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env.run"
    dotenv.write_text(
        '# comment\nCONTAINER_NAME=fuseki\nexport FUSEKI_PORT="3035"\nEMPTY=\n',
        encoding="utf-8",
    )
    parsed = common.load_dotenv_file(dotenv)
    assert parsed == {"CONTAINER_NAME": "fuseki", "FUSEKI_PORT": "3035", "EMPTY": ""}

    merged = common.merge_env_with_dotenv(dotenv, {"FUSEKI_PORT": "4040"})
    assert merged["CONTAINER_NAME"] == "fuseki"
    assert merged["FUSEKI_PORT"] == "4040"


def test_detect_runtime_honors_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    container.set_runtime_override(None)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}" if name in {"podman", "docker"} else None)
    monkeypatch.delenv("PGFUSEKI_RUNTIME", raising=False)
    monkeypatch.delenv("ENGINE", raising=False)

    assert container.detect_runtime() == "podman"

    monkeypatch.setenv("ENGINE", "docker")
    assert container.detect_runtime() == "docker"

    monkeypatch.setenv("PGFUSEKI_RUNTIME", "podman")
    assert container.detect_runtime() == "podman"

    container.set_runtime_override("docker")
    assert container.detect_runtime() == "docker"
    container.set_runtime_override(None)


def test_probe_tcp_port_distinguishes_free_and_in_use() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        busy_port = srv.getsockname()[1]
        assert container.probe_tcp_port("127.0.0.1", busy_port) == "in_use"
        free_port = container.find_free_port("127.0.0.1", busy_port)
        assert free_port != busy_port


def test_cli_version_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["version", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    repo_root = common.find_repo_root()
    assert payload["version"] == version.read_project_version(repo_root)
    assert payload["image_tag"] == image.compute_image_tag(repo_root)
    assert payload["commit"]
    assert payload["commit_timestamp"]


def test_cli_help_overview_and_group_help(capsys: pytest.CaptureFixture[str]) -> None:
    # Bare invocation and `help` print structured overview with pgf alias reference.
    for argv in ([], ["help"]):
        assert cli.main(argv) == 0
        out = capsys.readouterr().out
        assert "Alias: pgf" in out
        assert "source .venv/bin/activate" in out
        assert "pgf help <command>" in out

    # `help <command>` prints that subcommand's help.
    assert cli.main(["help", "image"]) == 0
    assert "resolve-version" in capsys.readouterr().out

    # Calling a command group without a subcommand prints that group's help.
    assert cli.main(["dev"]) == 0
    dev_out = capsys.readouterr().out
    assert "upgrade" in dev_out and "delete" in dev_out

    # Unknown help topic returns exit code 2.
    assert cli.main(["help", "nonexistent"]) == 2
    assert "unknown help topic" in capsys.readouterr().err


def test_detect_pgf_alias_collision(tmp_path: Path) -> None:
    own_bin = tmp_path / "venv" / "bin"
    other_bin = tmp_path / "ext" / "bin"
    own_bin.mkdir(parents=True)
    other_bin.mkdir(parents=True)

    own_pgf = own_bin / "pgf"
    own_pgf.write_text("#!/bin/sh\n", encoding="utf-8")
    own_pgf.chmod(own_pgf.stat().st_mode | stat.S_IXUSR)

    # Only own venv has `pgf` -> no collision.
    path_env = os.pathsep.join([str(own_bin), str(other_bin)])
    assert cli.detect_pgf_alias_collision(path_env=path_env, venv_bin=own_bin) is None
    assert "external 'pgf'" not in cli.format_overview_help(collision=None)

    # External executable `pgf` on PATH -> collision reported.
    ext_pgf = other_bin / "pgf"
    ext_pgf.write_text("#!/bin/sh\n", encoding="utf-8")
    ext_pgf.chmod(ext_pgf.stat().st_mode | stat.S_IXUSR)
    found = cli.detect_pgf_alias_collision(path_env=path_env, venv_bin=own_bin)
    assert found == ext_pgf
    help_text = cli.format_overview_help(collision=found)
    assert f"external 'pgf' found at {ext_pgf}" in help_text


def test_detect_pgf_alias_does_not_self_collide_when_venv_python_is_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: symlinked `.venv/bin/python -> /usr/bin/python` must not cause `.venv/bin/pgf` to flag itself."""
    sys_bin = tmp_path / "sys_bin"
    venv_bin = tmp_path / ".venv" / "bin"
    sys_bin.mkdir(parents=True)
    venv_bin.mkdir(parents=True)

    real_py = sys_bin / "python3"
    real_py.write_text("#!/bin/sh\n", encoding="utf-8")
    real_py.chmod(real_py.stat().st_mode | stat.S_IXUSR)
    venv_py = venv_bin / "python"
    venv_py.symlink_to(real_py)

    venv_pgf = venv_bin / "pgf"
    venv_pgf.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_pgf.chmod(venv_pgf.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr("sys.executable", str(venv_py))
    monkeypatch.setattr("sys.argv", [str(venv_pgf), "help"])
    path_env = os.pathsep.join([str(venv_bin), str(sys_bin)])
    assert cli.detect_pgf_alias_collision(path_env=path_env) is None


def test_cli_color_honors_force_color_and_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    colored_help = cli.format_overview_help(collision=None)
    colored_ver = version.format_version(
        version.VersionInfo(
            version="0.1.17",
            image_tag="0.1.17-abc1234",
            image_ref="pgfuseki:0.1.17-abc1234",
            commit="abc1234",
            commit_timestamp="2026-12-21T19:00:00+01:00",
            release_tag="v0.1.10",
            release_commit="0896dfb",
            commits_since_release=5,
        )
    )
    assert "\033[" in colored_help
    assert "\033[" in colored_ver

    monkeypatch.setenv("NO_COLOR", "1")
    assert "\033[" not in cli.format_overview_help(collision=None)
    assert "\033[" not in version.format_version(
        version.VersionInfo(version="0.1.17", image_tag="0.1.17", image_ref="pgfuseki:0.1.17", is_release=True)
    )


def _git_cmd(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True)
    return res.stdout.strip()


def test_version_info_variant_a_and_image_tag_parity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_cmd(repo, "init", "-b", "main")
    _git_cmd(repo, "config", "user.email", "test@example.com")
    _git_cmd(repo, "config", "user.name", "Test User")
    (repo / "config").mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "entrypoint.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "config" / "config.ttl").write_text("# cfg\n", encoding="utf-8")
    (repo / ".cz.toml").write_text('[tool.commitizen]\nversion = "0.2.0"\n', encoding="utf-8")
    _git_cmd(repo, "add", ".")
    _git_cmd(repo, "commit", "-m", "chore: release 0.2.0")
    sha0 = _git_cmd(repo, "rev-parse", "--short=7", "HEAD")
    _git_cmd(repo, "tag", "v0.2.0")

    # 1. Exact clean release tag -> bare version, 0 commits ahead, matches image.compute_image_tag.
    info0 = version.get_version_info(repo)
    assert info0.is_release is True
    assert info0.image_tag == "0.2.0" == image.compute_image_tag(repo)
    assert info0.commits_since_release == 0
    assert info0.release_tag == "v0.2.0"
    assert info0.release_commit == sha0
    assert info0.commit_timestamp is not None
    rendered0 = version.format_version(info0)
    assert "pgfuseki 0.2.0" in rendered0
    assert "(release; clean worktree)" in rendered0
    assert f"at v0.2.0 ({sha0}) (0 commits ahead)" in rendered0

    # 2. One commit ahead -> singular "1 commit ahead", exact image tag parity.
    (repo / "Dockerfile").write_text("FROM scratch\n# c1\n", encoding="utf-8")
    _git_cmd(repo, "commit", "-am", "feat: first commit after release")
    sha1 = _git_cmd(repo, "rev-parse", "--short=7", "HEAD")
    info1 = version.get_version_info(repo)
    assert info1.is_release is False
    assert info1.image_tag == f"0.2.0-{sha1}" == image.compute_image_tag(repo)
    assert info1.commits_since_release == 1
    assert f"1 commit ahead of v0.2.0 ({sha0})" in version.format_version(info1)

    # 3. Two commits ahead + dirty worktree -> plural "2 commits ahead" + -dirty image tag parity.
    (repo / "Dockerfile").write_text("FROM scratch\n# c2\n", encoding="utf-8")
    _git_cmd(repo, "commit", "-am", "feat: second commit after release")
    sha2 = _git_cmd(repo, "rev-parse", "--short=7", "HEAD")
    (repo / "Dockerfile").write_text("FROM scratch\n# dirty\n", encoding="utf-8")
    info2 = version.get_version_info(repo)
    assert info2.dirty is True
    assert info2.image_tag == f"0.2.0-{sha2}-dirty" == image.compute_image_tag(repo)
    rendered2 = version.format_version(info2)
    assert f"pgfuseki 0.2.0-{sha2}-dirty" in rendered2
    assert "(unreleased; dirty worktree)" in rendered2
    assert f"2 commits ahead of v0.2.0 ({sha0})" in rendered2


def test_cli_auth_hash_password_stdin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("my-pass\n"))
    rc = cli.main(
        ["auth", "hash-password", "--user", "ops", "--roles", "admin", "--iterations", "100", "--password-stdin"]
    )
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith('ops = "$shiro1$SHA-256$100$')
    assert out.endswith('", admin')
    encoded = out.split("=", 1)[1].split(",", 1)[0].strip()
    assert auth.verify_shiro1_sha256_hash("my-pass", encoded)


def test_shiro1_invalid_inputs_rejected() -> None:
    with pytest.raises(ValueError, match="iterations"):
        auth.shiro1_sha256_hash("pw", iterations=0)

    for bad in (
        "",
        "plaintext",
        "$shiro1$MD5$1$AAAA$BBBB",
        "$shiro1$SHA-256$notanint$AAAA$BBBB",
        "$shiro1$SHA-256$0$AAAA$BBBB",
        "$shiro1$SHA-256$-5$AAAA$BBBB",
        "$shiro1$SHA-256$1$!!!not-base64!!!$BBBB",
        "$shiro1$SHA-256$1$AAAA",
    ):
        assert not auth.verify_shiro1_sha256_hash("pw", bad)


def test_http_client_basic_auth_ping_wait_and_status() -> None:
    expected_auth = http_client.basic_auth_header("admin", "s3cr3t")
    ping_calls = {"count": 0}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/$/ping":
                ping_calls["count"] += 1
                if ping_calls["count"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    return
                body = b"2026-04-20T12:00:00.000+00:00\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/$/server":
                if self.headers.get("Authorization") != expected_auth:
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"version": "6.4.0", "datasets": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # First /$/ping returns 503; wait_for_healthy retries until 200.
        stamp = http_client.wait_for_healthy("127.0.0.1", port, timeout=5.0, poll_interval=0.05)
        assert stamp == "2026-04-20T12:00:00.000+00:00"
        assert ping_calls["count"] == 2
        assert http_client.ping_fuseki("127.0.0.1", port) == "2026-04-20T12:00:00.000+00:00"

        # /$/server requires valid Basic Auth; missing/wrong credentials return None.
        assert http_client.get_server_status("127.0.0.1", port) is None
        assert http_client.get_server_status("127.0.0.1", port, auth=("admin", "wrong")) is None
        status = http_client.get_server_status("127.0.0.1", port, auth=("admin", "s3cr3t"))
        assert status == {"version": "6.4.0", "datasets": []}
    finally:
        server.shutdown()
        server.server_close()

    # After server closes, transport errors return None rather than raising.
    assert http_client.ping_fuseki("127.0.0.1", port, timeout=0.5) is None
    assert http_client.get_server_status("127.0.0.1", port, auth=("admin", "s3cr3t"), timeout=0.5) is None
