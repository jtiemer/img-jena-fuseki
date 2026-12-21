"""Shared constants, repo discovery, dotenv parsing, and subprocess helpers."""

from __future__ import annotations

import difflib
import os
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NoReturn

from perfectly_good_fuseki.style import red

DEFAULT_IMAGE_NAME = "pgfuseki"
DEFAULT_CONTAINER_NAME = "fuseki"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3030
DEFAULT_HEALTH_ENDPOINT = "/$/ping"


def die(msg: str, code: int = 1) -> NoReturn:
    """Print an error message to stderr and exit."""
    print(f"{red('error:', stream=sys.stderr)} {msg}", file=sys.stderr)
    sys.exit(code)


def parse_env_port(name: str, default: int, env: Mapping[str, str] | None = None) -> int:
    """Parse a TCP port from an environment variable, exiting cleanly on invalid input."""
    source = env if env is not None else os.environ
    raw = source.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        port = int(raw.strip())
    except ValueError:
        die(f"invalid {name}: {raw!r} (must be an integer between 1 and 65535)")
    if not (1 <= port <= 65535):
        die(f"invalid {name}: {raw!r} (port out of range 1..65535)")
    return port


def find_repo_root(start: Path | None = None) -> Path:
    """Locate the repository root containing `Dockerfile` and `pyproject.toml`."""
    candidates: list[Path] = []
    if start is not None:
        candidates.append(start.resolve())
    candidates.append(Path.cwd().resolve())
    candidates.append(Path(__file__).resolve().parent)

    for base in candidates:
        for parent in (base, *base.parents):
            if (parent / "Dockerfile").is_file() and (parent / "pyproject.toml").is_file():
                return parent
    die("could not locate repository root (expected Dockerfile and pyproject.toml)")


def load_dotenv_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a `.env.*` file without mutating `os.environ`."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def merge_env_with_dotenv(
    dotenv_path: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return dotenv values overlaid by `base_env` (caller env always wins)."""
    merged = load_dotenv_file(dotenv_path)
    source = base_env if base_env is not None else os.environ
    for key, val in source.items():
        merged[key] = val
    return merged


def suggest_match(value: str, choices: Iterable[str]) -> str:
    """Return a `' Did you mean: ...?'` suffix when a close choice exists."""
    matches = difflib.get_close_matches(value, list(choices), n=2, cutoff=0.5)
    return f" Did you mean: {', '.join(matches)}?" if matches else ""


def format_cmd(cmd: list[str]) -> str:
    """Format an argv list for dry-run / diagnostic display."""
    return shlex.join(cmd)


def run_cmd(
    cmd: list[str],
    *,
    capture: bool = False,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess with list argv (`shell=False`) and clean error reporting."""
    try:
        return subprocess.run(
            cmd,
            text=True,
            capture_output=capture,
            check=check,
            env=dict(env) if env is not None else None,
            cwd=str(cwd) if cwd is not None else None,
        )
    except FileNotFoundError:
        die(f"required command not found: {cmd[0]}")
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        detail = f": {stderr}" if stderr else f" (exit {exc.returncode})"
        die(f"command failed: {format_cmd(cmd)}{detail}", code=exc.returncode)
