"""Unit tests for `pgfuseki image` build, version resolution, and prune helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from perfectly_good_fuseki import cli, common, container, image


def test_resolve_latest_fuseki_version_maven_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    xml = "<metadata><versioning><latest>6.4.0</latest></versioning></metadata>"
    monkeypatch.setattr(image, "_fetch_text", lambda url, timeout=15.0: xml if "maven" in url else None)
    assert image.resolve_latest_fuseki_version() == "6.4.0"


def test_resolve_latest_fuseki_version_apache_semver_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    html = (
        '<a href="apache-jena-fuseki-5.9.0.tar.gz">5.9.0</a>'
        '<a href="apache-jena-fuseki-5.10.2.tar.gz">5.10.2</a>'
        '<a href="apache-jena-fuseki-5.2.1.tar.gz">5.2.1</a>'
    )
    monkeypatch.setattr(image, "_fetch_text", lambda url, timeout=15.0: None if "maven" in url else html)
    assert image.resolve_latest_fuseki_version() == "5.10.2"


def test_compute_image_tag_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    root = common.find_repo_root()
    monkeypatch.setattr(image, "_short_commit_sha", lambda _root: "abc1234")
    monkeypatch.setattr(image, "read_project_version", lambda _root: "0.1.13")

    assert image.compute_image_tag(root) == "0.1.13-abc1234"
    assert image.compute_image_tag(root, release=True) == "0.1.13"
    assert image.compute_image_tag(root, for_tests=True) == "0.1.13-test"
    assert image.compute_image_tag(root, tag="custom-tag") == "custom-tag"
    assert image.compute_image_tag(root, tag="dev") == "0.1.13-abc1234"


def test_build_image_dry_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    container.set_runtime_override(None)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}" if name == "podman" else None)
    monkeypatch.delenv("ENGINE", raising=False)
    monkeypatch.delenv("PGFUSEKI_RUNTIME", raising=False)

    rc = cli.main(
        [
            "image",
            "build",
            "--tag",
            "0.1.13-test",
            "--fuseki-version",
            "6.4.0",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "podman build" in out
    assert "FUSEKI_VERSION=6.4.0" in out
    assert "pgfuseki:0.1.13-test" in out
    assert "podman tag pgfuseki:0.1.13-test pgfuseki:latest" in out


def test_prune_images_respects_runtime_and_removes_dangling(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run_cmd(cmd: list[str], *, capture: bool = False, check: bool = True, **kwargs: object):
        calls.append(cmd)
        if cmd[1] == "images":
            return subprocess.CompletedProcess(cmd, 0, stdout="sha256:aaa\nsha256:bbb\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}" if name in {"docker", "podman"} else None)
    monkeypatch.setenv("ENGINE", "docker")
    monkeypatch.setattr(image, "run_cmd", fake_run_cmd)

    removed = image.prune_images()
    assert removed == 2
    assert calls[0] == ["docker", "images", "--filter", "dangling=true", "--format", "{{.ID}}"]
    assert calls[1] == ["docker", "rmi", "sha256:aaa"]
    assert calls[2] == ["docker", "rmi", "sha256:bbb"]


def test_build_image_uses_dotenv_without_clobbering_caller_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.13"\n', encoding="utf-8")
    (tmp_path / ".env.build").write_text("FUSEKI_VERSION=5.0.0\nIMAGE_NAME=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("FUSEKI_VERSION", "6.4.0")
    monkeypatch.delenv("IMAGE_NAME", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)

    recorded: list[list[str]] = []
    monkeypatch.setattr(
        image,
        "run_cmd",
        lambda cmd, **kw: recorded.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    ref = image.build_image(repo_root=tmp_path, tag="test-override", runtime="docker")
    assert ref == "from-dotenv:test-override"
    assert "FUSEKI_VERSION=6.4.0" in recorded[0]
    assert "JENA_CLI_TOOLS_VERSION=6.4.0" in recorded[0]


def test_fetch_text_rejects_non_https_urls() -> None:
    with pytest.raises(ValueError, match="non-HTTPS"):
        image._fetch_text("http://downloads.apache.org/jena/binaries/")


def test_resolve_latest_fuseki_version_fails_closed_when_all_sources_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image, "_fetch_text", lambda _url, timeout=15.0: None)
    with pytest.raises(SystemExit) as excinfo:
        image.resolve_latest_fuseki_version()
    assert excinfo.value.code == 1
