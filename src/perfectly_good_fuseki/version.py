"""Version, git release-distance provenance, and image-tag parity helpers."""

import re
import subprocess
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from perfectly_good_fuseki import __version__
from perfectly_good_fuseki.common import DEFAULT_IMAGE_NAME
from perfectly_good_fuseki.style import bold, cyan, dim, green, yellow

_GIT_DESCRIBE_RE = re.compile(r"^(?P<tag>.+)-(?P<distance>\d+)-g(?P<commit>[0-9a-fA-F]+)$")
_SEMVER_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?P<pre>-.+)?$")


def compute_release_floating_tags(version: str, existing_tags: Iterable[str] = ()) -> list[str]:
    """Compute monotonic SemVer floating container tags (`X.Y`, `X`, `latest`) for a release.

    Prereleases (`X.Y.Z-...`) never move floating tags. Backport releases on older lines
    (e.g., `0.2.2` when `0.3.0` already exists) move `:0.2` if they are the highest `0.2.*`
    release without regressing `:latest` (or higher major tags).
    """
    match = _SEMVER_RE.fullmatch(version.strip())
    if not match:
        raise ValueError(f"invalid SemVer version: {version!r}")
    if match.group("pre"):
        return []

    target = (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))
    stable_versions: set[tuple[int, int, int]] = {target}
    for raw_tag in existing_tags:
        cleaned = raw_tag.strip()
        if cleaned.startswith("v"):
            cleaned = cleaned[1:]
        tag_match = _SEMVER_RE.fullmatch(cleaned)
        if tag_match and not tag_match.group("pre"):
            stable_versions.add(
                (int(tag_match.group("major")), int(tag_match.group("minor")), int(tag_match.group("patch")))
            )

    floating: list[str] = []
    same_minor = [v for v in stable_versions if v[0] == target[0] and v[1] == target[1]]
    if target == max(same_minor):
        floating.append(f"{target[0]}.{target[1]}")

    if target[0] >= 1:
        same_major = [v for v in stable_versions if v[0] == target[0]]
        if target == max(same_major):
            floating.append(str(target[0]))

    if target == max(stable_versions):
        floating.append("latest")

    return floating


@dataclass(frozen=True)
class VersionInfo:
    """Resolved project version, image tag parity, and git release provenance."""

    version: str
    image_tag: str
    image_ref: str
    is_release: bool = False
    commit: str | None = None
    commit_timestamp: str | None = None
    dirty: bool = False
    release_tag: str | None = None
    release_commit: str | None = None
    commits_since_release: int | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "image_tag": self.image_tag,
            "image_ref": self.image_ref,
            "is_release": self.is_release,
            "commit": self.commit,
            "commit_timestamp": self.commit_timestamp,
            "dirty": self.dirty,
            "release_tag": self.release_tag,
            "release_commit": self.release_commit,
            "commits_since_release": self.commits_since_release,
        }


def read_project_version(repo_root: Path | None = None) -> str:
    """Read the authoritative project version from `.cz.toml` / `pyproject.toml`."""
    if repo_root is not None:
        cz_path = repo_root / ".cz.toml"
        if cz_path.is_file():
            data = tomllib.loads(cz_path.read_text(encoding="utf-8"))
            ver = data.get("tool", {}).get("commitizen", {}).get("version")
            if isinstance(ver, str) and ver:
                return ver
        py_path = repo_root / "pyproject.toml"
        if py_path.is_file():
            data = tomllib.loads(py_path.read_text(encoding="utf-8"))
            ver = data.get("project", {}).get("version")
            if isinstance(ver, str) and ver:
                return ver
    return __version__


def _run_git_proc(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            text=True,
            capture_output=True,
            check=False,
            timeout=2.0,
        )
    except OSError, subprocess.SubprocessError:
        return None


def _run_git(args: list[str], cwd: Path) -> str | None:
    res = _run_git_proc(cwd, *args)
    if res is None or res.returncode != 0:
        return None
    return (res.stdout or "").strip()


def short_commit_sha(repo_root: Path) -> str:
    """Return the short commit hash for `HEAD`, or `'unknown'` outside a git repo."""
    sha = _run_git(["rev-parse", "--short=7", "HEAD"], repo_root)
    return sha if sha else "unknown"


def full_commit_sha(repo_root: Path) -> str:
    """Return the full 40-char commit hash for `HEAD`, or `'unknown'` outside a git repo."""
    sha = _run_git(["rev-parse", "HEAD"], repo_root)
    return sha if sha else "unknown"


def commit_timestamp_utc(repo_root: Path) -> str | None:
    """Return the RFC 3339 UTC timestamp for `HEAD`, or `None` outside a git repo."""
    return _run_git(["show", "-s", "--format=%cI", "HEAD"], repo_root) or None


def is_clean_worktree(repo_root: Path) -> bool:
    """Return True when tracked files and image-build inputs have no uncommitted changes."""
    tracked = _run_git_proc(repo_root, "status", "--porcelain", "--untracked-files=no")
    if tracked is None or tracked.returncode != 0 or tracked.stdout.strip():
        return False
    build_inputs = _run_git_proc(
        repo_root,
        "status",
        "--porcelain",
        "--",
        "Dockerfile",
        "entrypoint.sh",
        "lib",
        "config",
        "certs",
    )
    return build_inputs is not None and build_inputs.returncode == 0 and not build_inputs.stdout.strip()


def has_exact_release_tag(repo_root: Path, version: str) -> bool:
    """Return True iff the working tree is clean and `HEAD` carries an exact `v<version>` release tag."""
    if not is_clean_worktree(repo_root):
        return False
    tags_res = _run_git_proc(repo_root, "tag", "--points-at", "HEAD")
    if tags_res is None or tags_res.returncode != 0:
        return False
    tags = {line.strip() for line in tags_res.stdout.splitlines() if line.strip()}
    return f"v{version}" in tags or version in tags


def get_version_info(repo_root: Path | None = None, *, image_name: str = DEFAULT_IMAGE_NAME) -> VersionInfo:
    """Resolve current version, exact image tag parity, and git release provenance."""
    version = read_project_version(repo_root)
    if repo_root is None or not (repo_root / ".git").exists():
        return VersionInfo(
            version=version,
            image_tag=version,
            image_ref=f"{image_name}:{version}",
            is_release=False,
        )

    commit = short_commit_sha(repo_root)
    commit_out = None if commit == "unknown" else commit
    commit_timestamp = _run_git(["show", "-s", "--format=%cI", "HEAD"], repo_root) or None
    clean = is_clean_worktree(repo_root)
    dirty = not clean
    is_release = has_exact_release_tag(repo_root, version)

    if is_release:
        image_tag = version
    else:
        dirty_suffix = "-dirty" if dirty else ""
        image_tag = f"{version}-{commit}{dirty_suffix}"

    described = _run_git(["describe", "--tags", "--long", "--abbrev=7", "--match", "v*"], repo_root)
    if not described:
        described = _run_git(["describe", "--tags", "--long", "--abbrev=7"], repo_root)

    release_tag: str | None = None
    release_commit: str | None = None
    commits_since_release: int | None = None
    if described:
        match = _GIT_DESCRIBE_RE.match(described)
        if match:
            release_tag = match.group("tag")
            commits_since_release = int(match.group("distance"))
            release_commit = _run_git(["rev-parse", "--short=7", f"{release_tag}^{{commit}}"], repo_root) or None

    return VersionInfo(
        version=version,
        image_tag=image_tag,
        image_ref=f"{image_name}:{image_tag}",
        is_release=is_release,
        commit=commit_out,
        commit_timestamp=commit_timestamp,
        dirty=dirty,
        release_tag=release_tag,
        release_commit=release_commit,
        commits_since_release=commits_since_release,
    )


def format_version(info: VersionInfo) -> str:
    """Format `VersionInfo` into a streamlined, Variant A multi-line summary."""
    state_kind = green("release") if info.is_release else yellow("unreleased")
    worktree = yellow("dirty worktree") if info.dirty else green("clean worktree")

    lines = [
        f"{bold('pgfuseki')} {cyan(info.image_tag)}",
        f"  {dim('Image tag:')}  {cyan(info.image_ref)} ({state_kind}; {worktree})",
    ]
    if info.commit:
        ts = f" {dim(f'({info.commit_timestamp})')}" if info.commit_timestamp else ""
        lines.append(f"  {dim('Commit:')}     {cyan(info.commit)}{ts}")

    if info.release_tag is not None and info.commits_since_release is not None:
        rel_sha = f" {dim(f'({info.release_commit})')}" if info.release_commit else ""
        if info.commits_since_release == 0:
            lines.append(
                f"  {dim('Release:')}    {green(f'at {info.release_tag}')}{rel_sha} {dim('(0 commits ahead)')}"
            )
        else:
            unit = "commit" if info.commits_since_release == 1 else "commits"
            distance = yellow(f"{info.commits_since_release} {unit}")
            lines.append(f"  {dim('Release:')}    {distance} ahead of {cyan(info.release_tag)}{rel_sha}")
    else:
        lines.append(f"  {dim('Release:')}    {dim('no release tags yet')}")

    return "\n".join(lines)
