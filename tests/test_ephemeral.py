"""Offline unit tests for ephemeral integration-test container labeling, pacing, and orphan sweeping."""

import json
import os
import subprocess

import pytest

import ephemeral


def test_ephemeral_label_args_and_pid_liveness() -> None:
    args = ephemeral.ephemeral_label_args(pid=4242)
    assert args == ["--label", "pgfuseki.ephemeral=test", "--label", "pgfuseki.test.pid=4242"]
    assert ephemeral.is_pid_alive(os.getpid())
    assert not ephemeral.is_pid_alive(0)
    assert not ephemeral.is_pid_alive(-1)


def test_teardown_pace_seconds_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGFUSEKI_TEARDOWN_PACE_SECONDS", raising=False)
    monkeypatch.delenv("CI", raising=False)
    assert ephemeral.teardown_pace_seconds("podman") == pytest.approx(0.15)
    assert ephemeral.teardown_pace_seconds("docker") == 0.0

    monkeypatch.setenv("CI", "true")
    assert ephemeral.teardown_pace_seconds("podman") == 0.0

    monkeypatch.setenv("PGFUSEKI_TEARDOWN_PACE_SECONDS", "0.25")
    assert ephemeral.teardown_pace_seconds("podman") == pytest.approx(0.25)
    monkeypatch.setenv("PGFUSEKI_TEARDOWN_PACE_SECONDS", "0")
    assert ephemeral.teardown_pace_seconds("podman") == 0.0


def test_teardown_ephemeral_orders_stop_rm_and_volume_rm_with_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[object] = []

    def fake_run_cmd(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        events.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PGFUSEKI_TEARDOWN_PACE_SECONDS", "0.1")
    monkeypatch.setattr(ephemeral, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(ephemeral.time, "sleep", lambda sec: events.append(("sleep", sec)))

    ephemeral.teardown_ephemeral("podman", container="pgfuseki-it-abc", volume="pgfuseki-it-data-abc")
    assert events == [
        ["podman", "stop", "-t", "2", "pgfuseki-it-abc"],
        ("sleep", 0.1),
        ["podman", "rm", "-f", "pgfuseki-it-abc"],
        ("sleep", 0.1),
        ["podman", "volume", "rm", "-f", "pgfuseki-it-data-abc"],
    ]


def test_sweep_stale_ephemeral_resources_spares_live_pid_and_sweeps_dead_or_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_pid = 11111
    dead_pid = 99999
    current_pid = 22222
    swept: list[tuple[str | None, str | None]] = []

    def fake_run_cmd(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["podman", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="c-live\nc-dead\nc-self\n", stderr="")
        if cmd[:2] == ["podman", "inspect"]:
            cid = cmd[2]
            pid_map = {"c-live": str(live_pid), "c-dead": str(dead_pid), "c-self": str(current_pid)}
            payload = [{"Config": {"Labels": {ephemeral.PID_LABEL_KEY: pid_map[cid]}}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[:3] == ["podman", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="v-live\nv-dead\n", stderr="")
        if cmd[:3] == ["podman", "volume", "inspect"]:
            vid = cmd[3]
            pid_map = {"v-live": str(live_pid), "v-dead": str(dead_pid)}
            payload = [{"Labels": {ephemeral.PID_LABEL_KEY: pid_map[vid]}}]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(ephemeral, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(ephemeral, "is_pid_alive", lambda pid: pid in {live_pid, current_pid})
    monkeypatch.setattr(
        ephemeral,
        "teardown_ephemeral",
        lambda _rt, *, container=None, volume=None: swept.append((container, volume)),
    )

    c_count, v_count = ephemeral.sweep_stale_ephemeral_resources("podman", include_pid=current_pid)
    assert (c_count, v_count) == (2, 1)
    assert swept == [("c-dead", None), ("c-self", None), (None, "v-dead")]
