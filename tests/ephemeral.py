"""Lifecycle, labeling, orphan-sweeping, and journald-friendly teardown helpers for integration tests."""

import json
import os
import time

from perfectly_good_fuseki.common import run_cmd

EPHEMERAL_LABEL_KEY = "pgfuseki.ephemeral"
EPHEMERAL_LABEL_VALUE = "test"
EPHEMERAL_LABEL = f"{EPHEMERAL_LABEL_KEY}={EPHEMERAL_LABEL_VALUE}"
PID_LABEL_KEY = "pgfuseki.test.pid"

_DEFAULT_PODMAN_TEARDOWN_PACE_SECONDS = 0.15


def ephemeral_label_args(*, pid: int | None = None) -> list[str]:
    """Return `--label` flags marking an ephemeral integration test container or volume."""
    owner_pid = os.getpid() if pid is None else pid
    return ["--label", EPHEMERAL_LABEL, "--label", f"{PID_LABEL_KEY}={owner_pid}"]


def is_pid_alive(pid: int) -> bool:
    """Return True if a local process with `pid` currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def teardown_pace_seconds(runtime: str) -> float:
    """Return inter-step teardown pause (seconds) to avoid dropping Podman journald events.

    Defaults to `0.15`s on local Podman (overridable via `PGFUSEKI_TEARDOWN_PACE_SECONDS`),
    and `0.0`s on Docker or inside CI (`CI=true`).
    """
    override = os.environ.get("PGFUSEKI_TEARDOWN_PACE_SECONDS")
    if override is not None and override.strip() != "":
        try:
            return max(0.0, float(override))
        except ValueError:
            return 0.0
    if os.environ.get("CI", "").lower() in {"1", "true", "yes"}:
        return 0.0
    return _DEFAULT_PODMAN_TEARDOWN_PACE_SECONDS if runtime == "podman" else 0.0


def teardown_ephemeral(
    runtime: str,
    *,
    container: str | None = None,
    volume: str | None = None,
) -> None:
    """Gracefully stop then remove an ephemeral test container and its named volume."""
    pace = teardown_pace_seconds(runtime)
    if container:
        run_cmd([runtime, "stop", "-t", "2", container], capture=True, check=False)
        if pace > 0:
            time.sleep(pace)
        run_cmd([runtime, "rm", "-f", container], capture=True, check=False)
    if volume:
        if pace > 0:
            time.sleep(pace)
        run_cmd([runtime, "volume", "rm", "-f", volume], capture=True, check=False)


def _owner_pid_from_inspect(raw_json: str, *, is_volume: bool) -> int | None:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    entry = data[0]
    labels = entry.get("Labels") if is_volume else (entry.get("Config") or {}).get("Labels")
    if not isinstance(labels, dict):
        return None
    raw_pid = labels.get(PID_LABEL_KEY)
    if raw_pid is None:
        return None
    try:
        return int(str(raw_pid).strip())
    except ValueError:
        return None


def _should_sweep(owner_pid: int | None, *, include_pid: int | None) -> bool:
    if owner_pid is None:
        return True
    if include_pid is not None and owner_pid == include_pid:
        return True
    return not is_pid_alive(owner_pid)


def sweep_stale_ephemeral_resources(runtime: str, *, include_pid: int | None = None) -> tuple[int, int]:
    """Remove orphaned `pgfuseki.ephemeral=test` containers and volumes whose owner PID is dead.

    Returns `(containers_removed, volumes_removed)`. Live containers owned by another active
    pytest PID are left untouched.
    """
    removed_containers = 0
    ps_res = run_cmd(
        [runtime, "ps", "-a", "-q", "--filter", f"label={EPHEMERAL_LABEL}"],
        capture=True,
        check=False,
    )
    if ps_res.returncode == 0:
        for cid in [line.strip() for line in (ps_res.stdout or "").splitlines() if line.strip()]:
            insp = run_cmd([runtime, "inspect", cid], capture=True, check=False)
            owner_pid = _owner_pid_from_inspect(insp.stdout or "", is_volume=False) if insp.returncode == 0 else None
            if _should_sweep(owner_pid, include_pid=include_pid):
                teardown_ephemeral(runtime, container=cid)
                removed_containers += 1

    removed_volumes = 0
    vol_res = run_cmd(
        [runtime, "volume", "ls", "-q", "--filter", f"label={EPHEMERAL_LABEL}"],
        capture=True,
        check=False,
    )
    if vol_res.returncode == 0:
        for vid in [line.strip() for line in (vol_res.stdout or "").splitlines() if line.strip()]:
            insp = run_cmd([runtime, "volume", "inspect", vid], capture=True, check=False)
            owner_pid = _owner_pid_from_inspect(insp.stdout or "", is_volume=True) if insp.returncode == 0 else None
            if _should_sweep(owner_pid, include_pid=include_pid):
                teardown_ephemeral(runtime, volume=vid)
                removed_volumes += 1

    return removed_containers, removed_volumes
