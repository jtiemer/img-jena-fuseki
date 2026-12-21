"""Container runtime autodetection (podman/docker), inspection, and TCP port probing."""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import sys
import time
from typing import Any

from perfectly_good_fuseki.common import die, run_cmd

_RUNTIME_OVERRIDE: str | None = None


def set_runtime_override(preferred: str | None) -> None:
    """Set an explicit CLI runtime override (`podman`, `docker`, or `auto`/None)."""
    global _RUNTIME_OVERRIDE
    _RUNTIME_OVERRIDE = None if (not preferred or preferred == "auto") else preferred


def detect_runtime(preferred: str | None = None) -> str:
    """Detect container runtime: `podman` preferred, `docker` fallback.

    Honors explicit `preferred`, CLI override, `PGFUSEKI_RUNTIME`, or `ENGINE`.
    """
    choice = (
        preferred or _RUNTIME_OVERRIDE or os.environ.get("PGFUSEKI_RUNTIME") or os.environ.get("ENGINE") or "auto"
    ).strip()
    if choice in {"podman", "docker"}:
        if shutil.which(choice):
            return choice
        die(f"requested container runtime '{choice}' not found on PATH")
    if choice != "auto":
        die(f"invalid container runtime '{choice}' (expected: auto, podman, docker)")

    for candidate in ("podman", "docker"):
        if shutil.which(candidate):
            return candidate
    die("no supported container runtime found on PATH (install podman or docker)")


def get_runtime() -> str:
    """Return the active container runtime binary name."""
    return detect_runtime()


def container_exists(name: str, *, runtime: str | None = None) -> bool:
    rt = detect_runtime(runtime)
    if rt == "podman":
        res = run_cmd([rt, "container", "exists", name], capture=True, check=False)
    else:
        res = run_cmd([rt, "container", "inspect", name], capture=True, check=False)
    return res.returncode == 0


def container_info(name: str, *, runtime: str | None = None) -> dict[str, Any] | None:
    rt = detect_runtime(runtime)
    if not container_exists(name, runtime=rt):
        return None
    res = run_cmd([rt, "inspect", name], capture=True, check=True)
    data = json.loads(res.stdout)
    return data[0] if data else None


def container_running(name: str, *, runtime: str | None = None) -> bool:
    info = container_info(name, runtime=runtime)
    return bool(info and (info.get("State") or {}).get("Running"))


def volume_exists(name: str, *, runtime: str | None = None) -> bool:
    rt = detect_runtime(runtime)
    res = run_cmd([rt, "volume", "inspect", name], capture=True, check=False)
    return res.returncode == 0


def image_exists(ref: str, *, runtime: str | None = None) -> bool:
    rt = detect_runtime(runtime)
    res = run_cmd([rt, "image", "inspect", ref], capture=True, check=False)
    return res.returncode == 0


def host_ports_from_info(info: dict[str, Any]) -> list[int]:
    """Extract published host TCP ports from a `podman`/`docker inspect` document."""
    ports = (info.get("NetworkSettings") or {}).get("Ports") or {}
    result: list[int] = []
    for bindings in ports.values():
        for binding in bindings or []:
            host_port = binding.get("HostPort")
            if host_port:
                try:
                    result.append(int(host_port))
                except ValueError:
                    continue
    return sorted(set(result))


def print_container_logs(name: str, *, tail: int = 50, runtime: str | None = None) -> None:
    rt = detect_runtime(runtime)
    res = run_cmd([rt, "logs", "--tail", str(tail), name], capture=True, check=False)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    if out:
        print(f"--- last {tail} log lines of '{name}' ---", file=sys.stderr)
        print(out, file=sys.stderr)


def probe_tcp_port(host: str, port: int) -> str:
    """Inspect local TCP bind state: `'free'`, `'time_wait'`, or `'in_use'`.

    Distinguishes an active `LISTEN` socket (`'in_use'`) from lingering kernel
    `TIME_WAIT` sockets (`'time_wait'`) by comparing bind without vs. with
    `SO_REUSEADDR`.
    """
    bind_host = host if host in {"127.0.0.1", "0.0.0.0"} else "127.0.0.1"  # noqa: S104 - local probe only
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1:
        try:
            s1.bind((bind_host, port))
            return "free"
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                return "free"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
        s2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s2.bind((bind_host, port))
            return "time_wait"
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return "in_use"
            return "free"


def wait_for_port_free(
    host: str,
    port: int,
    *,
    time_wait_timeout: float = 65.0,
    in_use_timeout: float = 5.0,
    poll_interval: float = 0.5,
) -> bool:
    """Wait briefly for `(host, port)` to become free (tolerating `TIME_WAIT`).

    Returns `True` once free, or `False` if the port remained busy past timeout.
    """
    state = probe_tcp_port(host, port)
    if state == "free":
        return True

    t0 = time.monotonic()
    announced_tw = False
    announced_in_use = False
    in_use_deadline = t0 + in_use_timeout
    tw_deadline = t0 + time_wait_timeout

    while True:
        if state == "free":
            if announced_tw or announced_in_use:
                print(f"Port {host}:{port} is now free.", file=sys.stderr)
            return True

        now = time.monotonic()
        if state == "in_use":
            if not announced_in_use:
                print(f"Waiting briefly for {host}:{port} to be released...", file=sys.stderr)
                announced_in_use = True
            if now >= in_use_deadline:
                return False
        else:
            if not announced_tw:
                print(f"Waiting for kernel TCP TIME_WAIT on {host}:{port} to clear...", file=sys.stderr)
                announced_tw = True
            if now >= tw_deadline:
                return False

        time.sleep(poll_interval)
        state = probe_tcp_port(host, port)


def find_free_port(host: str, start_port: int, *, max_attempts: int = 50) -> int:
    """Return the first free TCP port starting at `start_port`."""
    port = start_port
    for _ in range(max_attempts + 1):
        if probe_tcp_port(host, port) == "free":
            return port
        port += 1
    die(f"no free port found in range {start_port}-{start_port + max_attempts}")
