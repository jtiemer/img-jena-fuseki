"""Container image build, Fuseki version resolution, and dangling image pruning."""

import os
import re
from datetime import UTC, datetime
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
from perfectly_good_fuseki.jena import (
    APACHE_BINARIES_URL,
    MAVEN_METADATA_URL,
    _fetch_text,
    _semver_key,
    read_pinned_fuseki,
)
from perfectly_good_fuseki.style import cyan, dim, green
from perfectly_good_fuseki.version import (
    commit_timestamp_utc,
    full_commit_sha,
    has_exact_release_tag,
    is_clean_worktree,
    read_project_version,
    short_commit_sha,
)

DEFAULT_IMAGE_SOURCE = "https://github.com/jtiemer/perfectly-good-fuseki"

_MAVEN_LATEST_RE = re.compile(r"<latest>([0-9]+\.[0-9]+\.[0-9]+)</latest>")
_APACHE_TARBALL_RE = re.compile(r"apache-jena-fuseki-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.gz")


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
    return short_commit_sha(repo_root)


def _is_clean_worktree(repo_root: Path) -> bool:
    return is_clean_worktree(repo_root)


def _has_exact_release_tag(repo_root: Path, version: str) -> bool:
    return has_exact_release_tag(repo_root, version)


def compute_image_tag(
    repo_root: Path,
    *,
    tag: str | None = None,
    release: bool = False,
    for_tests: bool = False,
) -> str:
    """Compute the image tag matching standard SemVer + git-tag provenance policy.

    - Explicit `--tag` (except `"dev"`): used verbatim.
    - `--for-tests` / `FOR_TESTS=true`: `<version>-test`.
    - `--release` / `RELEASE_BUILD=true`: forces `<version>`.
    - Clean working tree at exact git tag `v<version>` (unless `--tag dev`): `<version>`.
    - Everything else (untagged `main`, feature branches, `--tag dev`): `<version>-<short-sha>`
      with `-dirty` appended whenever tracked files or image-build inputs have uncommitted changes.
    """
    if tag and tag != "dev":
        return tag

    version = read_project_version(repo_root)
    if for_tests:
        return f"{version}-test"
    if release:
        return version
    if tag != "dev" and _has_exact_release_tag(repo_root, version):
        return version
    dirty_suffix = "" if _is_clean_worktree(repo_root) else "-dirty"
    return f"{version}-{_short_commit_sha(repo_root)}{dirty_suffix}"


def should_tag_latest(
    repo_root: Path,
    *,
    tag: str | None = None,
    release: bool = False,
    for_tests: bool = False,
) -> bool:
    """Return True only when a build should advance `:latest` (clean release tags or `--release`)."""
    if for_tests or tag == "dev":
        return False
    if tag:
        return False
    if release:
        return True
    return _has_exact_release_tag(repo_root, read_project_version(repo_root))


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
    raw_tag = tag or env.get("IMAGE_TAG")
    eff_tag = compute_image_tag(
        root,
        tag=raw_tag,
        release=eff_release,
        for_tests=eff_for_tests,
    )
    move_latest = eff_tag != "latest" and should_tag_latest(
        root,
        tag=raw_tag,
        release=eff_release,
        for_tests=eff_for_tests,
    )
    pinned = read_pinned_fuseki(root) if (root / "fuseki-versions.env").is_file() else None
    eff_fuseki_ver = (
        fuseki_version
        or env.get("FUSEKI_VERSION")
        or (pinned.version if pinned is not None else resolve_latest_fuseki_version())
    )
    eff_jena_ver = jena_cli_version or env.get("JENA_CLI_TOOLS_VERSION") or eff_fuseki_ver
    eff_fuseki_sha = (
        env.get("FUSEKI_SHA512")
        if env.get("FUSEKI_SHA512")
        else (pinned.fuseki_sha512 if pinned is not None and eff_fuseki_ver == pinned.version else "")
    )
    eff_cli_sha = (
        env.get("JENA_CLI_SHA512")
        if env.get("JENA_CLI_SHA512")
        else (pinned.jena_cli_sha512 if pinned is not None and eff_jena_ver == pinned.version else "")
    )
    eff_oci_version = env.get("IMAGE_VERSION") or eff_tag
    eff_revision = env.get("IMAGE_REVISION") or full_commit_sha(root)
    eff_created = (
        env.get("IMAGE_CREATED") or commit_timestamp_utc(root) or datetime.now(UTC).isoformat(timespec="seconds")
    )
    gh_server = env.get("GITHUB_SERVER_URL", "").rstrip("/")
    gh_repo = env.get("GITHUB_REPOSITORY", "").strip("/")
    eff_source = env.get("IMAGE_SOURCE") or (
        f"{gh_server}/{gh_repo}" if gh_server and gh_repo else DEFAULT_IMAGE_SOURCE
    )
    rt = detect_runtime(runtime)

    full_ref = f"{eff_image}:{eff_tag}"
    build_cmd = [
        rt,
        "build",
        "--build-arg",
        f"FUSEKI_VERSION={eff_fuseki_ver}",
        "--build-arg",
        f"JENA_CLI_TOOLS_VERSION={eff_jena_ver}",
        "--build-arg",
        f"FUSEKI_SHA512={eff_fuseki_sha}",
        "--build-arg",
        f"JENA_CLI_SHA512={eff_cli_sha}",
        "--build-arg",
        f"IMAGE_VERSION={eff_oci_version}",
        "--build-arg",
        f"IMAGE_REVISION={eff_revision}",
        "--build-arg",
        f"IMAGE_CREATED={eff_created}",
        "--build-arg",
        f"IMAGE_SOURCE={eff_source}",
        "-t",
        full_ref,
        "-f",
        str(root / "Dockerfile"),
        str(root),
    ]
    tag_latest_cmd = [rt, "tag", full_ref, f"{eff_image}:latest"]

    if dry_run:
        print(f"{dim('[dry-run]')} {format_cmd(build_cmd)}")
        if move_latest:
            print(f"{dim('[dry-run]')} {format_cmd(tag_latest_cmd)}")
        return full_ref

    print(f"Using container engine: {cyan(rt)}")
    print(f"Building image: {cyan(full_ref)} {dim(f'(Fuseki {eff_fuseki_ver})')}")
    run_cmd(build_cmd)
    if move_latest:
        print(f"Tagging image: {cyan(f'{eff_image}:latest')}")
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
            print(f"{dim('[dry-run]')} {format_cmd(cmd)}")
            removed += 1
            continue
        print(f"{dim('[Prune]')} Removing dangling image: {cyan(image_id)}")
        rm_res = run_cmd(cmd, capture=True, check=False)
        if rm_res.returncode == 0:
            removed += 1
    print(f"{green('[Prune]')} Pruning complete. Cleaned up {removed} untagged image(s).")
    return removed
