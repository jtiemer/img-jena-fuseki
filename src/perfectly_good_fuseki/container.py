"""Container runtime autodetection (podman/docker), inspection, and TCP port probing."""

import errno
import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import Any

from perfectly_good_fuseki.common import DEFAULT_HOST, die, run_cmd
from perfectly_good_fuseki.http_client import ping_fuseki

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


def containers_using_mount(
    *,
    volume_name: str | None = None,
    host_dir: Path | None = None,
    exclude_container: str | None = None,
    runtime: str | None = None,
) -> list[str]:
    """Return names of running containers mounting `volume_name` or `host_dir` (for restore exclusivity)."""
    if not volume_name and host_dir is None:
        return []
    rt = detect_runtime(runtime)
    ps = run_cmd([rt, "ps", "-q"], capture=True, check=False)
    if ps.returncode != 0:
        return []
    cids = [line.strip() for line in (ps.stdout or "").splitlines() if line.strip()]
    if not cids:
        return []
    insp = run_cmd([rt, "inspect", *cids], capture=True, check=False)
    if insp.returncode != 0 or not (insp.stdout or "").strip():
        return []
    try:
        docs = json.loads(insp.stdout)
    except json.JSONDecodeError:
        return []

    target_dir_str = str(host_dir.resolve()) if host_dir is not None else None
    matched: list[str] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        raw_name = str(doc.get("Name") or "").lstrip("/")
        if exclude_container and raw_name == exclude_container:
            continue
        for mount in doc.get("Mounts") or ():
            if not isinstance(mount, dict):
                continue
            m_type = str(mount.get("Type") or "").lower()
            m_name = str(mount.get("Name") or "")
            m_src = str(mount.get("Source") or "")
            if volume_name and m_type == "volume" and m_name == volume_name:
                matched.append(raw_name or str(doc.get("Id", ""))[:12])
                break
            if target_dir_str is not None and m_src:
                try:
                    if str(Path(m_src).resolve()) == target_dir_str:
                        matched.append(raw_name or str(doc.get("Id", ""))[:12])
                        break
                except OSError:
                    continue
    return sorted(set(matched))


def _container_env_map(info: dict[str, Any]) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for entry in (info.get("Config") or {}).get("Env") or ():
        if isinstance(entry, str) and "=" in entry:
            k, v = entry.split("=", 1)
            env_map[k] = v
    return env_map


def _in_container_ping(name: str, *, runtime: str, enable_tls: bool, tls_port: str) -> bool:
    if enable_tls:
        probe_cmd = (
            'if [ -n "${TLS_HEALTHCHECK_CERT_PATH:-}" ] && [ -n "${TLS_HEALTHCHECK_KEY_PATH:-}" ]; then '
            f'curl -fsSk --max-time 3 --cert "$TLS_HEALTHCHECK_CERT_PATH" --key "$TLS_HEALTHCHECK_KEY_PATH" '
            f'"https://127.0.0.1:{tls_port}/$/ping"; '
            f'else curl -fsSk --max-time 3 "https://127.0.0.1:{tls_port}/$/ping"; fi'
        )
    else:
        probe_cmd = 'curl -fsS --max-time 3 "http://127.0.0.1:3030/$/ping"'
    res = run_cmd([runtime, "exec", name, "sh", "-c", probe_cmd], capture=True, check=False)
    return res.returncode == 0


def wait_for_container_ready(
    name: str,
    *,
    runtime: str | None = None,
    timeout: float = 45.0,
    poll_interval: float = 1.0,
) -> tuple[bool, str]:
    """Wait for a started Fuseki container to become ready across HTTP, HTTPS/mTLS, and unpublished-port modes.

    Returns `(True, detail)` when healthy, or `(False, reason)` if the container exits or times out.
    """
    rt = detect_runtime(runtime)
    deadline = time.monotonic() + timeout
    last_reason = f"timed out after {timeout:.0f}s"

    while True:
        info = container_info(name, runtime=rt)
        if info is None:
            return False, f"container {name!r} no longer exists"
        state = info.get("State") or {}
        if not state.get("Running"):
            exit_code = state.get("ExitCode")
            status = state.get("Status") or "exited"
            return False, f"container {name!r} is not running (status={status}, exit_code={exit_code})"

        health = state.get("Health") or {}
        health_status = str(health.get("Status") or "").lower()
        if health_status == "healthy":
            return True, "container healthcheck reported healthy"

        env_map = _container_env_map(info)
        enable_tls = env_map.get("ENABLE_TLS", "false").lower() == "true"
        tls_port = env_map.get("TLS_PORT", "8443")
        ports = host_ports_from_info(info)

        if not enable_tls and ports:
            stamp = ping_fuseki(DEFAULT_HOST, ports[0], timeout=2.5)
            if stamp is not None:
                return True, f"http://{DEFAULT_HOST}:{ports[0]}/$/ping ({stamp})"
            last_reason = f"http://{DEFAULT_HOST}:{ports[0]}/$/ping not yet reachable"
        else:
            if _in_container_ping(name, runtime=rt, enable_tls=enable_tls, tls_port=tls_port):
                scheme = "https" if enable_tls else "http"
                port_s = tls_port if enable_tls else "3030"
                return True, f"in-container {scheme}://127.0.0.1:{port_s}/$/ping OK"
            last_reason = f"in-container /$/ping not yet reachable (enable_tls={enable_tls})"

        if time.monotonic() >= deadline:
            return False, f"container {name!r} did not become ready within {timeout:.0f}s ({last_reason})"
        time.sleep(poll_interval)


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
