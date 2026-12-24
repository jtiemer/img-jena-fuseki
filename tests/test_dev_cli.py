"""Unit tests for `pgfuseki dev` container lifecycle and `pgfuseki data` TDB2 wrappers."""

import json
import subprocess
from pathlib import Path

import pytest

from perfectly_good_fuseki import cli, dev


def test_latest_dev_tag_filters_test_and_latest(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = "\n".join(
        [
            "2026-12-21 12:00:00 +0000 UTC|0.1.14-test",
            "2026-12-21 11:00:00 +0000 UTC|latest",
            "2026-12-21 10:00:00 +0000 UTC|0.1.14-abc1234",
            "2026-12-21 09:00:00 +0000 UTC|0.1.13-def5678",
            "2026-12-21 08:00:00 +0000 UTC|<none>",
        ]
    )
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "run_cmd", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, sample, ""))

    assert dev.latest_dev_tag("pgfuseki", runtime="docker") == "0.1.14-abc1234"


def test_dev_create_dry_run_builds_expected_command(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr(dev, "container_exists", lambda _name, runtime=None: False)
    monkeypatch.setattr(dev, "image_exists", lambda _ref, runtime=None: True)

    rc = cli.main(["--runtime", "podman", "dev", "create", "0.1.14-abc", "--port", "3035", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "podman volume create fuseki-dev-data" in out
    assert "podman run -d --name fuseki-dev --read-only" in out
    assert "-p 127.0.0.1:3035:3030" in out
    assert "pgfuseki:0.1.14-abc" in out


def test_dev_create_honors_explicit_non_loopback_host(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FUSEKI_HOST", "0.0.0.0")  # noqa: S104 - explicit non-loopback bind test
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr(dev, "container_exists", lambda _name, runtime=None: False)
    monkeypatch.setattr(dev, "image_exists", lambda _ref, runtime=None: True)

    rc = cli.main(["--runtime", "podman", "dev", "create", "0.1.14-abc", "--port", "3036", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "-p 0.0.0.0:3036:3030" in out


def test_dev_upgrade_preserves_stopped_and_running_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "image_exists", lambda _ref, runtime=None: True)
    monkeypatch.setattr(dev, "_choose_dev_port", lambda _h, port: port)
    monkeypatch.setattr(dev, "_wait_health_or_warn", lambda *a, **kw: None)

    recorded: list[list[str]] = []
    monkeypatch.setattr(
        dev,
        "run_cmd",
        lambda cmd, **kw: recorded.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    # Stopped container stays stopped (`docker create`)
    monkeypatch.setattr(
        dev,
        "container_info",
        lambda _name, runtime=None: {
            "State": {"Running": False},
            "NetworkSettings": {"Ports": {"3030/tcp": [{"HostPort": "3031"}]}},
        },
    )
    assert dev.dev_upgrade(tag="0.1.14-new", runtime="docker") == 0
    assert recorded[-2] == ["docker", "rm", "-f", "fuseki-dev"]
    assert recorded[-1][:2] == ["docker", "create"]
    assert "127.0.0.1:3031:3030" in recorded[-1]

    # Running container restarts (`docker run -d`)
    recorded.clear()
    monkeypatch.setattr(
        dev,
        "container_info",
        lambda _name, runtime=None: {
            "State": {"Running": True},
            "NetworkSettings": {"Ports": {"3030/tcp": [{"HostPort": "3032"}]}},
        },
    )
    assert dev.dev_upgrade(tag="0.1.14-new", runtime="docker") == 0
    assert recorded[-2] == ["docker", "rm", "-f", "fuseki-dev"]
    assert recorded[-1][:3] == ["docker", "run", "-d"]
    assert "127.0.0.1:3032:3030" in recorded[-1]


def test_dev_status_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(
        dev,
        "container_info",
        lambda _name, runtime=None: {
            "State": {"Running": True, "Status": "running"},
            "ImageName": "pgfuseki:0.1.14-abc",
            "NetworkSettings": {"Ports": {"3030/tcp": [{"HostPort": "3030"}]}},
        },
    )
    monkeypatch.setattr(dev, "volume_exists", lambda _vol, runtime=None: True)
    monkeypatch.setattr(dev, "ping_fuseki", lambda _h, _p, path="/$/ping": "2026-12-21T16:00:00Z")

    rc = cli.main(["--runtime", "docker", "dev", "status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "running"
    assert payload["healthy"] is True
    assert payload["ports"] == [3030]
    assert payload["data_volume_exists"] is True


def test_data_compact_stops_and_restarts_running_dev_container(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "image_exists", lambda _ref, runtime=None: True)
    monkeypatch.setattr(dev, "volume_exists", lambda _vol, runtime=None: True)
    monkeypatch.setattr(dev, "container_running", lambda _name, runtime=None: True)

    calls: list[list[str]] = []
    monkeypatch.setattr(
        dev,
        "run_cmd",
        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    rc = dev.data_compact(tag="0.1.14-abc", runtime="docker")
    assert rc == 0
    assert calls[0] == ["docker", "stop", "fuseki-dev"]
    assert "--entrypoint" in calls[1]
    assert "tdb2.tdbcompact" in calls[1]
    assert "--loc=/fuseki/data/default" in calls[1]
    assert calls[2] == ["docker", "start", "fuseki-dev"]


def test_data_load_mounts_rdf_file_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample_rdf = tmp_path / "sample.ttl"
    sample_rdf.write_text("@prefix ex: <http://example.org/> . ex:a ex:b ex:c .\n", encoding="utf-8")

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "image_exists", lambda _ref, runtime=None: True)
    monkeypatch.setattr(dev, "volume_exists", lambda _vol, runtime=None: True)
    monkeypatch.setattr(dev, "container_running", lambda _name, runtime=None: False)

    calls: list[list[str]] = []
    monkeypatch.setattr(
        dev,
        "run_cmd",
        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    rc = dev.data_load(sample_rdf, tag="0.1.14-abc", runtime="docker")
    assert rc == 0
    assert len(calls) == 1
    assert f"{sample_rdf.resolve()}:/import/sample.ttl:ro" in calls[0]
    assert any(arg.endswith(":/fuseki/config:ro") for arg in calls[0])
    assert "AssemblerStagingTool" in " ".join(calls[0])
    assert "jena.textindexer" in " ".join(calls[0])
    assert "/import/sample.ttl" in calls[0]

    # Explicit --no-reindex skips Lucene rebuild and calls tdb2.tdbloader directly.
    calls.clear()
    rc2 = dev.data_load(sample_rdf, reindex=False, tag="0.1.14-abc", runtime="docker")
    assert rc2 == 0
    assert len(calls) == 1
    assert "tdb2.tdbloader" in calls[0]
    assert "jena.textindexer" not in " ".join(calls[0])


def test_data_tool_restarts_dev_container_even_when_tdb2_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "image_exists", lambda _ref, runtime=None: True)
    monkeypatch.setattr(dev, "volume_exists", lambda _vol, runtime=None: True)
    monkeypatch.setattr(dev, "container_running", lambda _name, runtime=None: True)

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "tdb2.tdbcompact" in cmd:
            raise SystemExit(2)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(dev, "run_cmd", fake_run)

    with pytest.raises(SystemExit) as excinfo:
        dev.data_compact(tag="0.1.17-abc", runtime="docker")
    assert excinfo.value.code == 2
    assert calls[0] == ["docker", "stop", "fuseki-dev"]
    assert calls[-1] == ["docker", "start", "fuseki-dev"]


def test_dev_delete_preserves_volume_unless_purge_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "container_exists", lambda _name, runtime=None: True)
    monkeypatch.setattr(dev, "volume_exists", lambda _vol, runtime=None: True)

    calls: list[list[str]] = []
    monkeypatch.setattr(
        dev,
        "run_cmd",
        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    assert dev.dev_delete(purge_volume=False, runtime="docker") == 0
    assert calls == [["docker", "rm", "-f", "fuseki-dev"]]

    calls.clear()
    assert dev.dev_delete(purge_volume=True, runtime="docker") == 0
    assert calls == [
        ["docker", "rm", "-f", "fuseki-dev"],
        ["docker", "volume", "rm", "-f", "fuseki-dev-data"],
    ]


def test_dev_create_collision_respects_upgrade_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(dev, "container_exists", lambda _name, runtime=None: True)

    upgraded: list[bool] = []
    monkeypatch.setattr(dev, "dev_upgrade", lambda **kw: upgraded.append(True) or 0)

    assert dev.dev_create(upgrade_if_exists=False, runtime="docker") == 0
    assert upgraded == []
    assert "already exists" in capsys.readouterr().out

    assert dev.dev_create(upgrade_if_exists=True, runtime="docker") == 0
    assert upgraded == [True]
