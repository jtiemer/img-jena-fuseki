"""Local-first dependency and container image version/deprecation preflight checks for pytest."""

import importlib.metadata
import os
import re
import subprocess
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import InvalidVersion, Version

DEFAULT_MOTO_VERSION = "5.2.7"
MIN_MOTO_VERSION = "5.0.0"
DEFAULT_AZURITE_VERSION = "3.38.0"
MIN_AZURITE_VERSION = "3.30.0"
DEFAULT_CADDY_VERSION = "2.11.9-alpine"
MIN_CADDY_VERSION = "2.8.0"
MIN_BOTOCORE_SPEC = "botocore>=1.36"


def parse_ci_tools_env(path: Path) -> dict[str, str]:
    """Parse simple `KEY=VALUE` entries from `ci-tools.env`."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def parse_lock_versions(lock_path: Path) -> dict[str, str]:
    """Read pinned package versions from `uv.lock` (normalized lowercase names)."""
    if not lock_path.is_file():
        return {}
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    versions: dict[str, str] = {}
    for pkg in data.get("package", ()):
        name = pkg.get("name")
        version = pkg.get("version")
        if isinstance(name, str) and isinstance(version, str):
            versions[name.lower().replace("_", "-")] = version
    return versions


def _collect_required_specs(pyproject_path: Path) -> list[Requirement]:
    if not pyproject_path.is_file():
        return []
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    raw_specs: list[str] = []
    raw_specs.extend(data.get("dependency-groups", {}).get("dev", ()))
    for extra_pkgs in data.get("project", {}).get("optional-dependencies", {}).values():
        raw_specs.extend(extra_pkgs)

    seen: dict[str, Requirement] = {}
    for spec in raw_specs:
        req = Requirement(spec)
        norm = req.name.lower().replace("_", "-")
        if norm not in seen:
            seen[norm] = req
    if "boto3" in seen and "botocore" not in seen:
        seen["botocore"] = Requirement(MIN_BOTOCORE_SPEC)
    return list(seen.values())


def _lookup_installed_version(pkg_name: str, override: Mapping[str, str | None] | None) -> str | None:
    norm = pkg_name.lower().replace("_", "-")
    if override is not None:
        if norm in override:
            return override[norm]
        return override.get(pkg_name)
    try:
        return importlib.metadata.version(pkg_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def check_python_test_dependencies(
    repo_root: Path,
    *,
    installed_versions: Mapping[str, str | None] | None = None,
) -> list[str]:
    """Verify locally installed Python test/dev packages against `pyproject.toml` and `uv.lock`.

    Returns human-readable warning strings for missing, outdated, or lock-drifted packages.
    """
    reqs = _collect_required_specs(repo_root / "pyproject.toml")
    locked = parse_lock_versions(repo_root / "uv.lock")
    warnings_out: list[str] = []

    for req in reqs:
        norm = req.name.lower().replace("_", "-")
        installed = _lookup_installed_version(req.name, installed_versions)
        if installed is None:
            warnings_out.append(
                f"Local dependency '{req.name}' is not installed (required: {req}); run `uv sync --locked --group dev`."
            )
            continue

        try:
            inst_ver = Version(installed)
        except InvalidVersion:
            warnings_out.append(f"Local dependency '{req.name}' has unparseable version {installed!r}.")
            continue

        if req.specifier and inst_ver not in req.specifier:
            warnings_out.append(
                f"Local dependency '{req.name}' {installed} does not satisfy {req} "
                "(too old / incompatible for unit & integration tests); run `uv sync --locked --group dev`."
            )
            continue

        locked_str = locked.get(norm)
        if locked_str:
            try:
                locked_ver = Version(locked_str)
            except InvalidVersion:
                locked_ver = None
            if locked_ver is not None and inst_ver < locked_ver:
                warnings_out.append(
                    f"Local dependency '{req.name}' {installed} is older than uv.lock ({locked_str}); "
                    "run `uv sync --locked --group dev` to align with the testrunner."
                )

    return warnings_out


def resolve_moto_image_ref(
    repo_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return `(image_ref, pinned_version)` for the Moto S3 integration test container."""
    eff_env = os.environ if env is None else env
    ci_tools = parse_ci_tools_env(repo_root / "ci-tools.env")
    pinned = ci_tools.get("MOTO_VERSION", DEFAULT_MOTO_VERSION)
    override = eff_env.get("PGFUSEKI_MOTO_IMAGE", "").strip()
    if override:
        return override, pinned
    return f"docker.io/motoserver/moto:{pinned}", pinned


def check_moto_version_warning(
    detected_version: str | None,
    *,
    pinned_version: str,
    min_version: str = MIN_MOTO_VERSION,
) -> str | None:
    """Warn if a locally cached Moto container image is below minimum or behind the pinned version."""
    if not detected_version:
        return (
            f"Could not determine Moto version inside local container image (pinned: {pinned_version}); "
            "S3 Object Lock tests may behave unexpectedly."
        )
    try:
        inst_ver = Version(detected_version.strip())
        min_ver = Version(min_version)
        pin_ver = Version(pinned_version)
    except InvalidVersion:
        return f"Unparseable local Moto version {detected_version!r} (pinned: {pinned_version})."

    if inst_ver.release < min_ver.release:
        return (
            f"Local Moto image version {detected_version} is below minimum supported {min_version} "
            f"(pinned: {pinned_version}); pull docker.io/motoserver/moto:{pinned_version}."
        )
    if inst_ver.release < pin_ver.release:
        return (
            f"Local Moto image version {detected_version} is older than pinned {pinned_version}; "
            f"consider pulling docker.io/motoserver/moto:{pinned_version}."
        )
    return None


def resolve_azurite_image_ref(
    repo_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return `(image_ref, pinned_version)` for the Azurite Azure Blob integration test container."""
    eff_env = os.environ if env is None else env
    ci_tools = parse_ci_tools_env(repo_root / "ci-tools.env")
    pinned = ci_tools.get("AZURITE_VERSION", DEFAULT_AZURITE_VERSION)
    override = eff_env.get("PGFUSEKI_AZURITE_IMAGE", "").strip()
    if override:
        return override, pinned
    return f"mcr.microsoft.com/azure-storage/azurite:{pinned}", pinned


def check_azurite_version_warning(
    detected_version: str | None,
    *,
    pinned_version: str,
    min_version: str = MIN_AZURITE_VERSION,
) -> str | None:
    """Warn if a locally cached Azurite container image is below minimum or behind the pinned version."""
    if not detected_version:
        return (
            f"Could not determine Azurite version inside local container image (pinned: {pinned_version}); "
            "Azure Blob integration tests may behave unexpectedly."
        )
    try:
        inst_ver = Version(detected_version.strip())
        min_ver = Version(min_version)
        pin_ver = Version(pinned_version)
    except InvalidVersion:
        return f"Unparseable local Azurite version {detected_version!r} (pinned: {pinned_version})."

    if inst_ver.release < min_ver.release:
        return (
            f"Local Azurite image version {detected_version} is below minimum supported {min_version} "
            f"(pinned: {pinned_version}); pull mcr.microsoft.com/azure-storage/azurite:{pinned_version}."
        )
    if inst_ver.release < pin_ver.release:
        return (
            f"Local Azurite image version {detected_version} is older than pinned {pinned_version}; "
            f"consider pulling mcr.microsoft.com/azure-storage/azurite:{pinned_version}."
        )
    return None


def resolve_caddy_image_ref(
    repo_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return `(image_ref, pinned_version)` for the Caddy reverse-proxy integration test container."""
    eff_env = os.environ if env is None else env
    ci_tools = parse_ci_tools_env(repo_root / "ci-tools.env")
    pinned = ci_tools.get("CADDY_VERSION", DEFAULT_CADDY_VERSION)
    override = eff_env.get("PGFUSEKI_CADDY_IMAGE", "").strip()
    if override:
        return override, pinned
    return f"docker.io/library/caddy:{pinned}", pinned


def check_caddy_version_warning(
    detected_version: str | None,
    *,
    pinned_version: str,
    min_version: str = MIN_CADDY_VERSION,
) -> str | None:
    """Warn if a locally cached Caddy container image is below minimum or behind the pinned version."""
    if not detected_version:
        return (
            f"Could not determine Caddy version inside local container image (pinned: {pinned_version}); "
            "reverse-proxy TLS integration tests may behave unexpectedly."
        )
    # `caddy version` prints e.g. "v2.11.9 h1:..." -> extract leading version token.
    raw_ver = detected_version.strip().split()[0].lstrip("v")
    pin_base = pinned_version.split("-", 1)[0].lstrip("v")
    try:
        inst_ver = Version(raw_ver)
        min_ver = Version(min_version)
        pin_ver = Version(pin_base)
    except InvalidVersion:
        return f"Unparseable local Caddy version {detected_version!r} (pinned: {pinned_version})."

    if inst_ver.release < min_ver.release:
        return (
            f"Local Caddy image version {raw_ver} is below minimum supported {min_version} "
            f"(pinned: {pinned_version}); pull docker.io/library/caddy:{pinned_version}."
        )
    if inst_ver.release < pin_ver.release:
        return (
            f"Local Caddy image version {raw_ver} is older than pinned {pin_base}; "
            f"consider pulling docker.io/library/caddy:{pinned_version}."
        )
    return None


_STABLE_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def resolve_previous_release_image(
    repo_root: Path,
    *,
    env: Mapping[str, str] | None = None,
    existing_tags: Iterable[str] | None = None,
    current_version: str | None = None,
    is_exact_release: bool | None = None,
    image_repo: str = "ghcr.io/jtiemer/pgfuseki",
) -> tuple[str | None, str | None]:
    """Resolve `(image_ref, version)` for the previous released pgfuseki image (#187).

    Priority:
    1. Explicit `PGFUSEKI_UPGRADE_FROM_IMAGE` override.
    2. Highest stable `vX.Y.Z` git tag strictly below `current_version` when building an exact
       release tag, or `<= current_version` when testing unreleased commits after the latest tag.
    """
    eff_env = os.environ if env is None else env
    override = eff_env.get("PGFUSEKI_UPGRADE_FROM_IMAGE", "").strip()
    if override:
        return override, None

    from perfectly_good_fuseki.version import has_exact_release_tag, read_project_version

    cur_ver_str = current_version if current_version is not None else read_project_version(repo_root)
    cur_match = re.match(r"^(\d+)\.(\d+)\.(\d+)", cur_ver_str.strip())
    cur_tuple = (int(cur_match.group(1)), int(cur_match.group(2)), int(cur_match.group(3))) if cur_match else None

    exact_release = is_exact_release if is_exact_release is not None else has_exact_release_tag(repo_root, cur_ver_str)

    if existing_tags is None:
        res = subprocess.run(
            ["git", "tag", "-l", "v*"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        tags_iter: Iterable[str] = res.stdout.splitlines() if res.returncode == 0 else ()
    else:
        tags_iter = existing_tags

    candidates: list[tuple[tuple[int, int, int], str]] = []
    for raw_tag in tags_iter:
        m = _STABLE_TAG_RE.fullmatch(raw_tag.strip())
        if not m:
            continue
        ver_tuple = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if cur_tuple is not None:
            if exact_release and ver_tuple >= cur_tuple:
                continue
            if not exact_release and ver_tuple > cur_tuple:
                continue
        candidates.append((ver_tuple, f"{ver_tuple[0]}.{ver_tuple[1]}.{ver_tuple[2]}"))

    if not candidates:
        return None, None

    candidates.sort(key=lambda item: item[0], reverse=True)
    prev_ver = candidates[0][1]
    return f"{image_repo}:{prev_ver}", prev_ver
