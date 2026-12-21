"""Unit tests for the core `pgfuseki` Python dev CLI modules."""

from __future__ import annotations

import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from perfectly_good_fuseki import auth, cli, common, container, http_client, version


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
        if in_users and line.startswith(("admin =", "reader =")):
            encoded = line.split("=", 1)[1].split(",", 1)[0].strip()
            assert auth.verify_shiro1_sha256_hash("change-me", encoded)
            checked += 1
    assert checked == 2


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
    assert payload["version"] == version.read_project_version(common.find_repo_root())
    assert payload["commit"]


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
