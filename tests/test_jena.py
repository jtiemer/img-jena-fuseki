"""Unit tests for pinned `FUSEKI_VERSION` management, OSV advisory checks, and non-blocking notices."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from perfectly_good_fuseki import cli, jena

_SAMPLE_SHA_FUSEKI = "a" * 128
_SAMPLE_SHA_CLI = "b" * 128
_NEW_SHA_FUSEKI = "c" * 128
_NEW_SHA_CLI = "d" * 128


def _make_mini_repo(tmp_path: Path, version: str = "6.4.0") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "fuseki-versions.env").write_text(
        f"FUSEKI_VERSION={version}\nFUSEKI_SHA512={_SAMPLE_SHA_FUSEKI}\nJENA_CLI_SHA512={_SAMPLE_SHA_CLI}\n",
        encoding="utf-8",
    )
    (repo / "Dockerfile").write_text(
        f"FROM alpine:3.25\n"
        f"ARG FUSEKI_VERSION={version}\n"
        f"ARG JENA_CLI_TOOLS_VERSION=${{FUSEKI_VERSION}}\n"
        f"ARG FUSEKI_SHA512={_SAMPLE_SHA_FUSEKI}\n"
        f"ARG JENA_CLI_SHA512={_SAMPLE_SHA_CLI}\n",
        encoding="utf-8",
    )
    return repo


def test_read_pinned_fuseki_valid_and_invalid(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path, "6.4.0")
    pinned = jena.read_pinned_fuseki(repo)
    assert pinned.version == "6.4.0"
    assert pinned.fuseki_sha512 == _SAMPLE_SHA_FUSEKI
    assert pinned.jena_cli_sha512 == _SAMPLE_SHA_CLI

    (repo / "fuseki-versions.env").write_text(
        "FUSEKI_VERSION=not-semver\nFUSEKI_SHA512=short\nJENA_CLI_SHA512=short\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as excinfo:
        jena.read_pinned_fuseki(repo)
    assert excinfo.value.code == 1


def test_fetch_release_checksums_uses_archive_fallback_and_rejects_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate 6.3.0 only present on archive.apache.org (rotated off downloads.apache.org).
    def fake_fetch(url: str, *, timeout: float = 15.0) -> str | None:
        if "archive.apache.org" in url and "apache-jena-fuseki-6.3.0.tar.gz.sha512" in url:
            return f"{_NEW_SHA_FUSEKI}  apache-jena-fuseki-6.3.0.tar.gz\n"
        if "archive.apache.org" in url and "apache-jena-6.3.0.tar.gz.sha512" in url:
            return f"{_NEW_SHA_CLI}  apache-jena-6.3.0.tar.gz\n"
        return None

    monkeypatch.setattr(jena, "_fetch_text", fake_fetch)
    monkeypatch.setattr(jena, "_url_exists", lambda url, timeout=15.0: "archive.apache.org" in url and "6.3.0" in url)

    base, f_sha, c_sha = jena.fetch_release_checksums("6.3.0")
    assert base == jena.APACHE_ARCHIVE_URL
    assert f_sha == _NEW_SHA_FUSEKI
    assert c_sha == _NEW_SHA_CLI

    with pytest.raises(ValueError, match="not found"):
        jena.fetch_release_checksums("99.99.99")

    with pytest.raises(ValueError, match="invalid version format"):
        jena.fetch_release_checksums("6.4.0-SNAPSHOT")


def test_query_osv_advisories_parses_and_handles_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        jena,
        "_post_json",
        lambda _url, _payload, timeout=10.0: {
            "results": [
                {"vulns": [{"id": "GHSA-xxxx-1111-2222"}]},
                {"vulns": [{"id": "GHSA-xxxx-1111-2222"}]},  # duplicate across packages
                {},
            ]
        },
    )
    monkeypatch.setattr(
        jena,
        "_fetch_text",
        lambda _url, timeout=10.0: json.dumps(
            {
                "id": "GHSA-xxxx-1111-2222",
                "aliases": ["CVE-2026-99999"],
                "summary": "Example Jena advisory",
                "database_specific": {"severity": "HIGH"},
                "affected": [{"ranges": [{"events": [{"introduced": "0"}, {"fixed": "6.5.0"}]}]}],
            }
        ),
    )

    advisories = jena.query_osv_advisories("6.4.0")
    assert advisories is not None
    assert len(advisories) == 1
    assert advisories[0].aliases == ["CVE-2026-99999"]
    assert advisories[0].severity == "HIGH"
    assert advisories[0].fixed_version == "6.5.0"

    # Offline/error returns None gracefully.
    monkeypatch.setattr(jena, "_post_json", lambda _url, _payload, timeout=10.0: None)
    assert jena.query_osv_advisories("6.4.0") is None


def test_bump_fuseki_version_updates_both_files_and_supports_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_mini_repo(tmp_path, "6.4.0")
    monkeypatch.setattr(jena, "resolve_latest_fuseki_version", lambda timeout=15.0: "6.5.0")
    monkeypatch.setattr(
        jena,
        "fetch_release_checksums",
        lambda ver, timeout=15.0: (
            (jena.APACHE_BINARIES_URL, _NEW_SHA_FUSEKI, _NEW_SHA_CLI)
            if ver == "6.5.0"
            else (_ for _ in ()).throw(ValueError(f"not found: {ver}"))
        ),
    )
    monkeypatch.setattr(jena, "query_osv_advisories", lambda _ver, timeout=8.0: [])

    # Dry-run leaves repo files untouched.
    pin_dry, _, _ = jena.bump_fuseki_version(repo, "latest", dry_run=True)
    assert pin_dry.version == "6.5.0"
    assert jena.read_pinned_fuseki(repo).version == "6.4.0"

    # Real bump updates fuseki-versions.env and Dockerfile atomically.
    pin, src, advs = jena.bump_fuseki_version(repo, "latest")
    assert pin.version == "6.5.0"
    assert src == jena.APACHE_BINARIES_URL
    assert advs == []
    assert jena.read_pinned_fuseki(repo) == pin
    dockerfile_text = (repo / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG FUSEKI_VERSION=6.5.0" in dockerfile_text
    assert f"ARG FUSEKI_SHA512={_NEW_SHA_FUSEKI}" in dockerfile_text
    assert f"ARG JENA_CLI_SHA512={_NEW_SHA_CLI}" in dockerfile_text

    # Nonexistent specific version exits gracefully with code 1.
    with pytest.raises(SystemExit) as excinfo:
        jena.bump_fuseki_version(repo, "9.9.9")
    assert excinfo.value.code == 1


def test_check_jena_status_graceful_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_mini_repo(tmp_path, "6.4.0")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(jena, "resolve_latest_fuseki_version", lambda timeout=8.0: None)
    monkeypatch.setattr(jena, "query_osv_advisories", lambda _ver, timeout=8.0: None)

    result = jena.check_jena_status(repo)
    assert result.pinned_version == "6.4.0"
    assert result.latest_version is None
    assert not result.update_available
    assert not result.network_ok
    assert result.error is not None


def test_maybe_notify_update_cached_non_blocking_and_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _make_mini_repo(tmp_path, "6.4.0")
    cache_home = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.delenv("PGFUSEKI_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("CI", raising=False)

    spawned: list[Path] = []
    monkeypatch.setattr(jena, "_spawn_background_cache_refresh", lambda root: spawned.append(root))

    # 1. Missing cache triggers non-blocking background refresh and prints nothing yet.
    jena.maybe_notify_update(repo, force_tty=True)
    assert spawned == [repo]
    assert capsys.readouterr().err == ""

    # 2. Fresh cache with advisory + newer version prints concise stderr notices without respawning.
    spawned.clear()
    cache_file = jena.cache_file_path()
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(
            {
                "pinned_version": "6.4.0",
                "latest_version": "6.5.0",
                "update_available": True,
                "advisories": [{"id": "GHSA-1", "aliases": ["CVE-2026-12345"]}],
                "checked_epoch": time.time(),
            }
        ),
        encoding="utf-8",
    )
    jena.maybe_notify_update(repo, force_tty=True)
    assert spawned == []
    err = capsys.readouterr().err
    assert "CVE-2026-12345" in err
    assert "6.5.0" in err

    # 3. Opt-out via PGFUSEKI_NO_UPDATE_CHECK=1 stays silent.
    monkeypatch.setenv("PGFUSEKI_NO_UPDATE_CHECK", "1")
    jena.maybe_notify_update(repo, force_tty=True)
    assert capsys.readouterr().err == ""


def test_cli_jena_check_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli,
        "check_jena_status",
        lambda _root, timeout=8.0, write_cache=True: jena.JenaCheckResult(
            pinned_version="6.4.0",
            latest_version="6.4.0",
            update_available=False,
            advisories=[],
            checked_at="2026-04-20T00:00:00+00:00",
            network_ok=True,
        ),
    )
    rc = cli.main(["jena", "check", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pinned_version"] == "6.4.0"
    assert payload["update_available"] is False
    assert payload["network_ok"] is True
