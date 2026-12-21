"""Unit tests for the core `pgfuseki` Python dev CLI modules."""

from __future__ import annotations

import io
import json
import socket
from pathlib import Path

import pytest

from perfectly_good_fuseki import auth, cli, common, container, version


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
