"""Pinned Apache Jena / Fuseki version management, upstream checks, and OSV security advisories."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from perfectly_good_fuseki.common import die, load_dotenv_file
from perfectly_good_fuseki.style import cyan, red, yellow

FUSEKI_VERSIONS_FILE = "fuseki-versions.env"

MAVEN_METADATA_URL = "https://repo1.maven.org/maven2/org/apache/jena/jena-fuseki-server/maven-metadata.xml"
APACHE_BINARIES_URL = "https://downloads.apache.org/jena/binaries/"
APACHE_ARCHIVE_URL = "https://archive.apache.org/dist/jena/binaries/"
OSV_QUERYBATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL_TEMPLATE = "https://api.osv.dev/v1/vulns/{vuln_id}"

OSV_JENA_PACKAGES = (
    "org.apache.jena:jena-fuseki-server",
    "org.apache.jena:jena-core",
    "org.apache.jena:jena-arq",
)

CACHE_TTL_SECONDS = 86_400
_USER_AGENT = "perfectly-good-fuseki-dev-cli"

_SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_SHA512_RE = re.compile(r"^[0-9a-f]{128}$")
_MAVEN_LATEST_RE = re.compile(r"<latest>([0-9]+\.[0-9]+\.[0-9]+)</latest>")
_APACHE_TARBALL_RE = re.compile(r"apache-jena-fuseki-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.gz")


@dataclass(frozen=True)
class PinnedFuseki:
    """Pinned Apache Jena / Fuseki version and verified SHA-512 checksums."""

    version: str
    fuseki_sha512: str
    jena_cli_sha512: str


@dataclass(frozen=True)
class SecurityAdvisory:
    """Known vulnerability affecting the pinned Apache Jena / Fuseki release."""

    id: str
    aliases: list[str]
    summary: str
    severity: str
    fixed_version: str | None
    url: str


@dataclass(frozen=True)
class JenaCheckResult:
    """Result of comparing pinned `FUSEKI_VERSION` against upstream releases and OSV advisories."""

    pinned_version: str
    latest_version: str | None
    update_available: bool
    advisories: list[SecurityAdvisory]
    checked_at: str
    network_ok: bool
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "pinned_version": self.pinned_version,
            "latest_version": self.latest_version,
            "update_available": self.update_available,
            "advisories": [asdict(item) for item in self.advisories],
            "checked_at": self.checked_at,
            "network_ok": self.network_ok,
            "error": self.error,
        }


def _semver_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _require_https(url: str) -> None:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS URL: {url}")


def _fetch_text(url: str, *, timeout: float = 10.0) -> str | None:
    _require_https(url)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})  # noqa: S310 - HTTPS enforced above
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - HTTPS enforced above
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def _url_exists(url: str, *, timeout: float = 10.0) -> bool:
    _require_https(url)
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": _USER_AGENT})  # noqa: S310 - HTTPS enforced above
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - HTTPS enforced above
            return 200 <= resp.status < 400
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def _post_json(url: str, payload: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any] | None:
    _require_https(url)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - HTTPS enforced above
        url,
        data=body,
        method="POST",
        headers={
            "User-Agent": _USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - HTTPS enforced above
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else None
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError):
        return None


def read_pinned_fuseki(repo_root: Path) -> PinnedFuseki:
    """Read and validate pinned `FUSEKI_VERSION` and SHA-512 checksums from `fuseki-versions.env`."""
    path = repo_root / FUSEKI_VERSIONS_FILE
    if not path.is_file():
        die(f"missing pinned versions file: {path}")
    values = load_dotenv_file(path)
    version = values.get("FUSEKI_VERSION", "").strip()
    fuseki_sha = values.get("FUSEKI_SHA512", "").strip().lower()
    cli_sha = values.get("JENA_CLI_SHA512", "").strip().lower()

    if not _SEMVER_RE.match(version):
        die(f"invalid FUSEKI_VERSION in {FUSEKI_VERSIONS_FILE}: {version!r}")
    if not _SHA512_RE.match(fuseki_sha):
        die(f"invalid FUSEKI_SHA512 in {FUSEKI_VERSIONS_FILE}: expected 128 lowercase hex chars")
    if not _SHA512_RE.match(cli_sha):
        die(f"invalid JENA_CLI_SHA512 in {FUSEKI_VERSIONS_FILE}: expected 128 lowercase hex chars")
    return PinnedFuseki(version=version, fuseki_sha512=fuseki_sha, jena_cli_sha512=cli_sha)


def resolve_latest_fuseki_version(*, timeout: float = 10.0) -> str | None:
    """Resolve the latest stable Apache Jena / Fuseki version (Maven Central -> Apache fallback)."""
    xml = _fetch_text(MAVEN_METADATA_URL, timeout=timeout)
    if xml:
        match = _MAVEN_LATEST_RE.search(xml)
        if match:
            return match.group(1)

    index = _fetch_text(APACHE_BINARIES_URL, timeout=timeout)
    if index:
        versions = _APACHE_TARBALL_RE.findall(index)
        if versions:
            return max(versions, key=_semver_key)

    return None


def _extract_fixed_version(vuln: dict[str, Any]) -> str | None:
    for affected in vuln.get("affected", []) or []:
        if not isinstance(affected, dict):
            continue
        for rng in affected.get("ranges", []) or []:
            if not isinstance(rng, dict):
                continue
            for event in rng.get("events", []) or []:
                if isinstance(event, dict) and isinstance(event.get("fixed"), str):
                    return event["fixed"]
    return None


def _extract_severity(vuln: dict[str, Any]) -> str:
    db_specific = vuln.get("database_specific")
    if isinstance(db_specific, dict) and isinstance(db_specific.get("severity"), str):
        return db_specific["severity"]
    severities = vuln.get("severity")
    if isinstance(severities, list) and severities:
        first = severities[0]
        if isinstance(first, dict) and isinstance(first.get("score"), str):
            return first["score"]
    return "UNKNOWN"


def query_osv_advisories(version: str, *, timeout: float = 10.0) -> list[SecurityAdvisory] | None:
    """Query OSV.dev for known security advisories affecting Apache Jena/Fuseki `version`.

    Returns `None` if OSV is unreachable or returns malformed data.
    """
    payload = {
        "queries": [{"version": version, "package": {"name": pkg, "ecosystem": "Maven"}} for pkg in OSV_JENA_PACKAGES]
    }
    data = _post_json(OSV_QUERYBATCH_URL, payload, timeout=timeout)
    if data is None:
        return None

    results = data.get("results")
    if not isinstance(results, list):
        return None

    seen_ids: list[str] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        for vuln in entry.get("vulns", []) or []:
            if isinstance(vuln, dict) and isinstance(vuln.get("id"), str) and vuln["id"] not in seen_ids:
                seen_ids.append(vuln["id"])

    advisories: list[SecurityAdvisory] = []
    for vuln_id in seen_ids:
        raw_detail = _fetch_text(OSV_VULN_URL_TEMPLATE.format(vuln_id=vuln_id), timeout=timeout)
        detail: dict[str, Any] = {}
        if raw_detail:
            try:
                parsed = json.loads(raw_detail)
                if isinstance(parsed, dict):
                    detail = parsed
            except json.JSONDecodeError:
                detail = {}
        aliases = [a for a in (detail.get("aliases") or []) if isinstance(a, str)]
        raw_summary = detail.get("summary")
        summary = raw_summary.strip() if isinstance(raw_summary, str) else vuln_id
        advisories.append(
            SecurityAdvisory(
                id=vuln_id,
                aliases=aliases,
                summary=summary,
                severity=_extract_severity(detail),
                fixed_version=_extract_fixed_version(detail),
                url=f"https://osv.dev/vulnerability/{vuln_id}",
            )
        )
    return advisories


def _parse_sha512_file(content: str | None) -> str | None:
    if not content:
        return None
    token = content.strip().split()[0].lower() if content.strip() else ""
    return token if _SHA512_RE.match(token) else None


def fetch_release_checksums(version: str, *, timeout: float = 15.0) -> tuple[str, str, str]:
    """Verify official Apache Jena/Fuseki `version` exists and return `(base_url, fuseki_sha512, cli_sha512)`.

    Checks `downloads.apache.org` first, then `archive.apache.org`.
    Raises `ValueError` if `version` is malformed or cannot be verified on either Apache host.
    """
    if not _SEMVER_RE.match(version):
        raise ValueError(f"invalid version format {version!r}; expected X.Y.Z (e.g. 6.4.0)")

    fuseki_tar = f"apache-jena-fuseki-{version}.tar.gz"
    cli_tar = f"apache-jena-{version}.tar.gz"

    for base_url in (APACHE_BINARIES_URL, APACHE_ARCHIVE_URL):
        fuseki_sha = _parse_sha512_file(_fetch_text(f"{base_url}{fuseki_tar}.sha512", timeout=timeout))
        cli_sha = _parse_sha512_file(_fetch_text(f"{base_url}{cli_tar}.sha512", timeout=timeout))
        if not fuseki_sha or not cli_sha:
            continue
        if _url_exists(f"{base_url}{fuseki_tar}", timeout=timeout) and _url_exists(
            f"{base_url}{cli_tar}", timeout=timeout
        ):
            return base_url, fuseki_sha, cli_sha

    raise ValueError(
        f"Apache Jena/Fuseki release {version!r} was not found on downloads.apache.org or archive.apache.org "
        "(or network is unreachable)."
    )


def _render_versions_env(pinned: PinnedFuseki) -> str:
    return (
        "# Pinned Apache Jena / Fuseki release and official SHA-512 checksums.\n"
        "# Apache Jena releases Fuseki and the Jena CLI tools in strict lockstep.\n"
        "# Update via: uv run pgfuseki jena bump [latest|<x.y.z>]\n"
        f"FUSEKI_VERSION={pinned.version}\n"
        f"FUSEKI_SHA512={pinned.fuseki_sha512}\n"
        f"JENA_CLI_SHA512={pinned.jena_cli_sha512}\n"
    )


def _update_dockerfile_pins(dockerfile_path: Path, pinned: PinnedFuseki) -> None:
    text = dockerfile_path.read_text(encoding="utf-8")
    replacements = [
        (r"^ARG FUSEKI_VERSION=.*$", f"ARG FUSEKI_VERSION={pinned.version}"),
        (r"^ARG FUSEKI_SHA512=.*$", f"ARG FUSEKI_SHA512={pinned.fuseki_sha512}"),
        (r"^ARG JENA_CLI_SHA512=.*$", f"ARG JENA_CLI_SHA512={pinned.jena_cli_sha512}"),
    ]
    for pattern, repl in replacements:
        updated, count = re.subn(pattern, repl, text, count=1, flags=re.MULTILINE)
        if count != 1:
            die(f"failed to locate pinned ARG matching `{pattern}` in {dockerfile_path}")
        text = updated
    dockerfile_path.write_text(text, encoding="utf-8")


def bump_fuseki_version(
    repo_root: Path,
    target: str = "latest",
    *,
    dry_run: bool = False,
    timeout: float = 15.0,
) -> tuple[PinnedFuseki, str, list[SecurityAdvisory]]:
    """Bump pinned `FUSEKI_VERSION` + SHA-512 checksums in `fuseki-versions.env` and `Dockerfile`.

    Returns `(new_pin, source_base_url, advisories_on_target)`.
    """
    if target == "latest":
        resolved = resolve_latest_fuseki_version(timeout=timeout)
        if not resolved:
            die("unable to resolve latest Apache Jena/Fuseki release (network unavailable or upstream unreachable).")
        target_version = resolved
    else:
        target_version = target.strip().lstrip("v")

    try:
        base_url, fuseki_sha, cli_sha = fetch_release_checksums(target_version, timeout=timeout)
    except ValueError as exc:
        die(str(exc))

    new_pin = PinnedFuseki(version=target_version, fuseki_sha512=fuseki_sha, jena_cli_sha512=cli_sha)
    advisories = query_osv_advisories(target_version, timeout=min(timeout, 8.0)) or []

    if not dry_run:
        (repo_root / FUSEKI_VERSIONS_FILE).write_text(_render_versions_env(new_pin), encoding="utf-8")
        _update_dockerfile_pins(repo_root / "Dockerfile", new_pin)

    return new_pin, base_url, advisories


def cache_file_path() -> Path:
    """Return the XDG-compliant local cache path for background Jena update checks."""
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "pgfuseki" / "jena-status.json"


def _write_cache(result: JenaCheckResult) -> None:
    path = cache_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = result.as_dict()
        payload["checked_epoch"] = time.time()
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return


def _read_cache() -> dict[str, Any] | None:
    path = cache_file_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def check_jena_status(
    repo_root: Path,
    *,
    timeout: float = 8.0,
    write_cache: bool = True,
) -> JenaCheckResult:
    """Compare pinned `FUSEKI_VERSION` against upstream latest stable release and OSV advisories."""
    pinned = read_pinned_fuseki(repo_root)
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")

    latest = resolve_latest_fuseki_version(timeout=timeout)
    advisories = query_osv_advisories(pinned.version, timeout=timeout)

    errors: list[str] = []
    if latest is None:
        errors.append("upstream release check failed (offline or slow network)")
    if advisories is None:
        errors.append("OSV advisory query failed (offline or slow network)")

    network_ok = latest is not None and advisories is not None
    update_available = bool(latest and _semver_key(latest) > _semver_key(pinned.version))

    result = JenaCheckResult(
        pinned_version=pinned.version,
        latest_version=latest,
        update_available=update_available,
        advisories=advisories or [],
        checked_at=now_iso,
        network_ok=network_ok,
        error="; ".join(errors) if errors else None,
    )
    if write_cache and (latest is not None or advisories is not None):
        _write_cache(result)
    return result


def _spawn_background_cache_refresh(repo_root: Path) -> None:
    """Spawn a detached non-blocking subprocess to refresh the Jena update cache."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "perfectly_good_fuseki.cli", "jena", "_refresh-cache"],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return


def maybe_notify_update(repo_root: Path, *, force_tty: bool = False) -> None:
    """Print a non-blocking cached stderr notice if a newer Jena release or advisory is known.

    Never performs synchronous network I/O. Silently skips when `PGFUSEKI_NO_UPDATE_CHECK=1`,
    in CI (`CI=true`), or when `stderr` is not an interactive TTY (unless `force_tty=True`).
    """
    if os.environ.get("PGFUSEKI_NO_UPDATE_CHECK", "").lower() in {"1", "true", "yes"}:
        return
    if os.environ.get("CI", "").lower() in {"1", "true", "yes"}:
        return
    if not force_tty and not sys.stderr.isatty():
        return

    try:
        pinned = read_pinned_fuseki(repo_root)
    except SystemExit:
        return

    cached = _read_cache()
    now = time.time()
    cache_fresh = (
        cached is not None
        and cached.get("pinned_version") == pinned.version
        and isinstance(cached.get("checked_epoch"), (int, float))
        and (now - float(cached["checked_epoch"])) < CACHE_TTL_SECONDS
    )

    if not cache_fresh:
        _spawn_background_cache_refresh(repo_root)

    if cached is None or cached.get("pinned_version") != pinned.version:
        return

    advisories = cached.get("advisories") or []
    latest = cached.get("latest_version")
    update_available = bool(cached.get("update_available") and isinstance(latest, str))

    if advisories:
        ids = ", ".join(
            (a.get("aliases") or [a.get("id", "unknown")])[0] for a in advisories[:3] if isinstance(a, dict)
        )
        print(
            f"{red('[pgfuseki]', stream=sys.stderr)} Security advisory affecting Fuseki {pinned.version}: "
            f"{red(ids, stream=sys.stderr)}. Run `{cyan('pgf jena check', stream=sys.stderr)}` for details.",
            file=sys.stderr,
        )
    if update_available:
        bump_cmd = cyan("pgf jena bump latest", stream=sys.stderr)
        print(
            f"{yellow('[pgfuseki]', stream=sys.stderr)} Apache Jena/Fuseki {cyan(str(latest), stream=sys.stderr)} "
            f"is available (pinned: {pinned.version}). Run `{bump_cmd}` to update.",
            file=sys.stderr,
        )
