"""Container image build, Fuseki version resolution, and dangling image pruning."""

from __future__ import annotations

import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from perfectly_good_fuseki.common import (
    DEFAULT_IMAGE_NAME,
    die,
    find_repo_root,
    format_cmd,
    merge_env_with_dotenv,
    run_cmd,
)
from perfectly_good_fuseki.container import detect_runtime
from perfectly_good_fuseki.version import read_project_version

MAVEN_METADATA_URL = "https://repo1.maven.org/maven2/org/apache/jena/jena-fuseki-server/maven-metadata.xml"
APACHE_BINARIES_URL = "https://downloads.apache.org/jena/binaries/"

_MAVEN_LATEST_RE = re.compile(r"<latest>([0-9]+\.[0-9]+\.[0-9]+)</latest>")
_APACHE_TARBALL_RE = re.compile(r"apache-jena-fuseki-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.gz")


def _semver_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _fetch_text(url: str, *, timeout: float = 15.0) -> str | None:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-HTTPS URL: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "perfectly-good-fuseki-dev-cli"})  # noqa: S310 - HTTPS enforced above
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - HTTPS enforced above
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def resolve_latest_fuseki_version(*, timeout: float = 15.0) -> str:
    """Resolve the latest stable Apache Jena Fuseki version (Maven Central -> Apache fallback)."""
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

    die("unable to resolve latest Fuseki version from Maven Central or Apache; set FUSEKI_VERSION explicitly.")


def _short_commit_sha(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            text=True,
            capture_output=True,
            check=False,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = (res.stdout or "").strip()
    return sha if res.returncode == 0 and sha else "unknown"


def compute_image_tag(
    repo_root: Path,
    *,
    tag: str | None = None,
    release: bool = False,
    for_tests: bool = False,
) -> str:
    """Compute the image tag matching the repository's build tagging policy."""
    if tag and tag != "dev":
        return tag

    version = read_project_version(repo_root)
    if for_tests:
        return f"{version}-test"
    if release:
        return version
    return f"{version}-{_short_commit_sha(repo_root)}"


def build_image(
    *,
    repo_root: Path | None = None,
    image_name: str | None = None,
    tag: str | None = None,
    release: bool = False,
    for_tests: bool = False,
    fuseki_version: str | None = None,
    jena_cli_version: str | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> str:
    """Build the container image and tag `:latest` when building a non-latest tag."""
    root = repo_root if repo_root is not None else find_repo_root()
    env = merge_env_with_dotenv(root / ".env.build", os.environ)

    eff_image = image_name or env.get("IMAGE_NAME") or DEFAULT_IMAGE_NAME
    eff_release = release or env.get("RELEASE_BUILD", "").lower() == "true"
    eff_for_tests = for_tests or env.get("FOR_TESTS", "").lower() == "true"
    eff_tag = compute_image_tag(
        root,
        tag=tag or env.get("IMAGE_TAG"),
        release=eff_release,
        for_tests=eff_for_tests,
    )
    eff_fuseki_ver = fuseki_version or env.get("FUSEKI_VERSION") or resolve_latest_fuseki_version()
    eff_jena_ver = jena_cli_version or env.get("JENA_CLI_TOOLS_VERSION") or eff_fuseki_ver
    rt = detect_runtime(runtime)

    full_ref = f"{eff_image}:{eff_tag}"
    build_cmd = [
        rt,
        "build",
        "--build-arg",
        f"FUSEKI_VERSION={eff_fuseki_ver}",
        "--build-arg",
        f"JENA_CLI_TOOLS_VERSION={eff_jena_ver}",
        "-t",
        full_ref,
        "-f",
        str(root / "Dockerfile"),
        str(root),
    ]
    tag_latest_cmd = [rt, "tag", full_ref, f"{eff_image}:latest"]

    if dry_run:
        print(f"[dry-run] {format_cmd(build_cmd)}")
        if eff_tag != "latest":
            print(f"[dry-run] {format_cmd(tag_latest_cmd)}")
        return full_ref

    print(f"Using container engine: {rt}")
    print(f"Building image: {full_ref} (Fuseki {eff_fuseki_ver})")
    run_cmd(build_cmd)
    if eff_tag != "latest":
        print(f"Tagging image: {eff_image}:latest")
        run_cmd(tag_latest_cmd)
    return full_ref


def prune_images(*, runtime: str | None = None, dry_run: bool = False) -> int:
    """Remove dangling (untagged) local container images and return count removed."""
    rt = detect_runtime(runtime)
    res = run_cmd(
        [rt, "images", "--filter", "dangling=true", "--format", "{{.ID}}"],
        capture=True,
        check=False,
    )
    image_ids = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
    removed = 0
    for image_id in image_ids:
        cmd = [rt, "rmi", image_id]
        if dry_run:
            print(f"[dry-run] {format_cmd(cmd)}")
            removed += 1
            continue
        print(f"[Prune] Removing dangling image: {image_id}")
        rm_res = run_cmd(cmd, capture=True, check=False)
        if rm_res.returncode == 0:
            removed += 1
    print(f"[Prune] Pruning complete. Cleaned up {removed} untagged image(s).")
    return removed
