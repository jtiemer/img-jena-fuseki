"""Version and git commit provenance helpers for `pgfuseki version`."""

from __future__ import annotations

import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from perfectly_good_fuseki import __version__

_GIT_DESCRIBE_RE = re.compile(r"^(?P<tag>.+)-(?P<distance>\d+)-g(?P<commit>[0-9a-fA-F]+)(?P<dirty>-dirty)?$")


@dataclass(frozen=True)
class VersionInfo:
    """Resolved project version and git provenance."""

    version: str
    commit: str | None = None
    commits_since_tag: int | None = None
    dirty: bool = False
    date: str | None = None
    base_tag: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "commit": self.commit,
            "commits_since_tag": self.commits_since_tag,
            "dirty": self.dirty,
            "date": self.date,
            "base_tag": self.base_tag,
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


def _run_git(args: list[str], cwd: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            check=False,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return (res.stdout or "").strip()


def get_version_info(repo_root: Path | None = None) -> VersionInfo:
    """Resolve current version alongside git commit/tag provenance."""
    version = read_project_version(repo_root)
    if repo_root is None or not (repo_root / ".git").exists():
        return VersionInfo(version=version)

    date = _run_git(["show", "-s", "--format=%cs", "HEAD"], repo_root) or None
    described = _run_git(["describe", "--tags", "--long", "--dirty", "--abbrev=7"], repo_root)
    if described:
        match = _GIT_DESCRIBE_RE.match(described)
        if match:
            return VersionInfo(
                version=version,
                commit=match.group("commit"),
                commits_since_tag=int(match.group("distance")),
                dirty=bool(match.group("dirty")),
                date=date,
                base_tag=match.group("tag"),
            )

    commit = _run_git(["rev-parse", "--short=7", "HEAD"], repo_root) or None
    porcelain = _run_git(["status", "--porcelain"], repo_root) or ""
    return VersionInfo(
        version=version,
        commit=commit,
        commits_since_tag=None,
        dirty=bool(porcelain),
        date=date,
        base_tag=None,
    )


def format_version(info: VersionInfo) -> str:
    """Format `VersionInfo` into a compact single-line summary."""
    parts = [f"pgfuseki {info.version}"]
    meta: list[str] = []
    if info.commit:
        meta.append(info.commit)
    if info.commits_since_tag:
        meta.append(f"+{info.commits_since_tag} since {info.base_tag or 'tag'}")
    if info.dirty:
        meta.append("dirty")
    if info.date:
        meta.append(info.date)
    if meta:
        parts.append(f"({', '.join(meta)})")
    return " ".join(parts)
