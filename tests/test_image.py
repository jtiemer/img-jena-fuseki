"""Unit tests for `pgfuseki image` build, version resolution, and prune helpers."""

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
    monkeypatch.setattr(image, "read_project_version", lambda _root: "0.1.17")
    monkeypatch.setattr(image, "_is_clean_worktree", lambda _root: True)
    monkeypatch.setattr(image, "_has_exact_release_tag", lambda _root, _ver: False)

    assert image.compute_image_tag(root) == "0.1.17-abc1234"
    assert not image.should_tag_latest(root)
    assert image.compute_image_tag(root, release=True) == "0.1.17"
    assert image.should_tag_latest(root, release=True)
    assert image.compute_image_tag(root, for_tests=True) == "0.1.17-test"
    assert not image.should_tag_latest(root, for_tests=True)
    assert image.compute_image_tag(root, tag="custom-tag") == "custom-tag"
    assert not image.should_tag_latest(root, tag="custom-tag")
    assert image.compute_image_tag(root, tag="dev") == "0.1.17-abc1234"
    assert not image.should_tag_latest(root, tag="dev")

    # Dirty worktree appends -dirty and does not advance :latest.
    monkeypatch.setattr(image, "_is_clean_worktree", lambda _root: False)
    assert image.compute_image_tag(root) == "0.1.17-abc1234-dirty"
    assert image.compute_image_tag(root, tag="dev") == "0.1.17-abc1234-dirty"

    # Clean exact release tag selects bare `<version>` and advances `:latest`, unless `--tag dev` / `--for-tests`.
    monkeypatch.setattr(image, "_is_clean_worktree", lambda _root: True)
    monkeypatch.setattr(image, "_has_exact_release_tag", lambda _root, _ver: True)
    assert image.compute_image_tag(root) == "0.1.17"
    assert image.should_tag_latest(root)
    assert image.compute_image_tag(root, tag="dev") == "0.1.17-abc1234"
    assert not image.should_tag_latest(root, tag="dev")
    assert image.compute_image_tag(root, for_tests=True) == "0.1.17-test"
    assert not image.should_tag_latest(root, for_tests=True)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )
    return res.stdout.strip()


def test_compute_image_tag_git_state_detection(tmp_path: Path) -> None:
    """Verify Variant A `<version>` vs `<version>-<sha>[-dirty]` tagging across real git states."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "config").mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "entrypoint.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "config" / "config.ttl").write_text("# cfg\n", encoding="utf-8")
    (repo / ".cz.toml").write_text('[tool.commitizen]\nversion = "0.1.0"\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial 0.1.0")
    sha0 = _git(repo, "rev-parse", "--short", "HEAD")

    # 1. Untagged commit on main (even clean) -> `<version>-<sha>`, does NOT advance `:latest`.
    assert image.compute_image_tag(repo) == f"0.1.0-{sha0}"
    assert not image.should_tag_latest(repo)

    # 2. Exact git release tag `v0.1.0` on clean worktree -> bare `0.1.0` and advances `:latest`.
    _git(repo, "tag", "v0.1.0")
    assert image.compute_image_tag(repo) == "0.1.0"
    assert image.should_tag_latest(repo)

    # 3. Untracked non-build file (scratch notes) does not dirty the release tag,
    #    whereas untracked build inputs (config/) or tracked modifications append `-dirty` and block `:latest`.
    (repo / "NOTES.md").write_text("scratch\n", encoding="utf-8")
    assert image.compute_image_tag(repo) == "0.1.0"

    (repo / "config" / "extra.ttl").write_text("# extra\n", encoding="utf-8")
    assert image.compute_image_tag(repo) == f"0.1.0-{sha0}-dirty"
    assert not image.should_tag_latest(repo)
    (repo / "config" / "extra.ttl").unlink()

    (repo / "Dockerfile").write_text("FROM scratch\n# dirty\n", encoding="utf-8")
    assert image.compute_image_tag(repo) == f"0.1.0-{sha0}-dirty"
    assert not image.should_tag_latest(repo)
    _git(repo, "checkout", "--", "Dockerfile")
    assert image.compute_image_tag(repo) == "0.1.0"

    # 4. Commits ahead of tag `v0.1.0` (on main or a feature branch) -> `<version>-<sha>`, no `:latest`.
    _git(repo, "checkout", "-b", "feat/123-demo")
    (repo / "Dockerfile").write_text("FROM scratch\n# feature\n", encoding="utf-8")
    _git(repo, "commit", "-am", "feat: next change")
    feat_sha = _git(repo, "rev-parse", "--short", "HEAD")
    assert image.compute_image_tag(repo) == f"0.1.0-{feat_sha}"
    assert not image.should_tag_latest(repo)

    # 5. Detached HEAD on release tag `v0.1.0` still gets bare `0.1.0`, unless `--tag dev` is passed.
    _git(repo, "checkout", "--detach", "v0.1.0")
    assert image.compute_image_tag(repo) == "0.1.0"
    assert image.should_tag_latest(repo)
    assert image.compute_image_tag(repo, tag="dev") == f"0.1.0-{sha0}"
    assert not image.should_tag_latest(repo, tag="dev")


def test_build_image_dry_run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    container.set_runtime_override(None)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}" if name == "podman" else None)
    monkeypatch.delenv("ENGINE", raising=False)
    monkeypatch.delenv("PGFUSEKI_RUNTIME", raising=False)

    # Test/custom builds must NOT clobber `:latest`.
    rc = cli.main(
        [
            "image",
            "build",
            "--tag",
            "0.1.17-test",
            "--fuseki-version",
            "6.4.0",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "podman build" in out
    assert "FUSEKI_VERSION=6.4.0" in out
    assert "pgfuseki:0.1.17-test" in out
    assert "pgfuseki:latest" not in out

    # Release builds advance `:latest`.
    expected_version = image.read_project_version(common.find_repo_root())
    rc_rel = cli.main(["image", "build", "--release", "--fuseki-version", "6.4.0", "--dry-run"])
    assert rc_rel == 0
    out_rel = capsys.readouterr().out
    assert f"podman tag pgfuseki:{expected_version} pgfuseki:latest" in out_rel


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


def test_build_image_uses_pinned_fuseki_version_and_checksums_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha_f = "1" * 128
    sha_c = "2" * 128
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.17"\n', encoding="utf-8")
    (tmp_path / "fuseki-versions.env").write_text(
        f"FUSEKI_VERSION=6.4.0\nFUSEKI_SHA512={sha_f}\nJENA_CLI_SHA512={sha_c}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("FUSEKI_VERSION", raising=False)
    monkeypatch.delenv("JENA_CLI_TOOLS_VERSION", raising=False)
    monkeypatch.delenv("FUSEKI_SHA512", raising=False)
    monkeypatch.delenv("JENA_CLI_SHA512", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(
        image,
        "resolve_latest_fuseki_version",
        lambda: (_ for _ in ()).throw(AssertionError("pinned build must not hit network")),
    )

    recorded: list[list[str]] = []
    monkeypatch.setattr(
        image,
        "run_cmd",
        lambda cmd, **kw: recorded.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    image.build_image(repo_root=tmp_path, tag="pinned-test", runtime="docker")
    assert "FUSEKI_VERSION=6.4.0" in recorded[0]
    assert f"FUSEKI_SHA512={sha_f}" in recorded[0]
    assert f"JENA_CLI_SHA512={sha_c}" in recorded[0]

    # Overriding FUSEKI_VERSION to an unpinned version clears SHA-512 build-args so Dockerfile fetches matching .sha512.
    recorded.clear()
    image.build_image(repo_root=tmp_path, tag="override-test", fuseki_version="6.3.0", runtime="docker")
    assert "FUSEKI_VERSION=6.3.0" in recorded[0]
    assert "FUSEKI_SHA512=" in recorded[0]
    assert "JENA_CLI_SHA512=" in recorded[0]


def test_build_image_passes_oci_metadata_build_args_and_fork_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.17"\n', encoding="utf-8")
    monkeypatch.setenv("FUSEKI_VERSION", "6.4.0")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme-corp/custom-fuseki")
    monkeypatch.delenv("IMAGE_SOURCE", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)

    recorded: list[list[str]] = []
    monkeypatch.setattr(
        image,
        "run_cmd",
        lambda cmd, **kw: recorded.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    image.build_image(repo_root=tmp_path, tag="0.2.0", runtime="docker")
    cmd = recorded[0]
    assert "IMAGE_VERSION=0.2.0" in cmd
    assert any(arg.startswith("IMAGE_REVISION=") for arg in cmd)
    assert any(arg.startswith("IMAGE_CREATED=") and len(arg) > len("IMAGE_CREATED=") for arg in cmd)
    assert "IMAGE_SOURCE=https://github.com/acme-corp/custom-fuseki" in cmd

    # Explicit IMAGE_VERSION decouples the OCI version label from an arch-scoped local tag.
    recorded.clear()
    monkeypatch.setenv("IMAGE_VERSION", "0.2.0")
    image.build_image(repo_root=tmp_path, tag="0.2.0-arm64", runtime="docker")
    assert "IMAGE_VERSION=0.2.0" in recorded[0]
    assert "pgfuseki:0.2.0-arm64" in recorded[0]
