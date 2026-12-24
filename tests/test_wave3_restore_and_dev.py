"""Offline unit tests for Wave 3 restore safety, exclusivity, readiness, and midnight GFS retention (#174-#179)."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from perfectly_good_fuseki import container
from perfectly_good_fuseki.backup import (
    BackupConfig,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    PipelineConfig,
    RestoreError,
    RetentionConfig,
    load_backup_config,
    run_backup,
    run_restore,
)
from perfectly_good_fuseki.backup import engine as backup_engine

SAMPLE_NQ = b'<http://example.org/s> <http://www.w3.org/2000/01/rdf-schema#label> "hello" .\n'


# ── #174 (F17): Midnight GFS Tier Classification vs Conservative RPO Backdate ─


@pytest.mark.parametrize(
    ("tz_name", "local_dt", "expected_tier", "expected_days"),
    [
        # Exact midnight Jan 1 UTC -> yearly (NOT demoted to Dec 31 daily!)
        ("UTC", datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC), "yearly", 365),
        # 23:59:30 Dec 31 UTC -> still daily
        ("UTC", datetime(2026, 12, 31, 23, 59, 30, tzinfo=UTC), "daily", 7),
        # Exact midnight 1st of month -> monthly
        ("UTC", datetime(2026, 5, 1, 0, 0, 0, tzinfo=UTC), "monthly", 90),
        # Exact midnight Sunday -> weekly
        ("UTC", datetime(2026, 5, 3, 0, 0, 0, tzinfo=UTC), "weekly", 28),
        # Non-UTC timezone (Europe/Berlin): Jan 1 00:00:00 CET = Dec 31 23:00:00 UTC -> yearly!
        ("Europe/Berlin", datetime(2027, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("Europe/Berlin")), "yearly", 365),
        # DST spring-forward Sunday midnight in Europe/Berlin (2026-03-29 00:00:00 CET) -> weekly!
        ("Europe/Berlin", datetime(2026, 3, 29, 0, 0, 0, tzinfo=ZoneInfo("Europe/Berlin")), "weekly", 28),
    ],
)
def test_midnight_gfs_tier_classification_uses_actual_start_time(
    tmp_path: Path,
    tz_name: str,
    local_dt: datetime,
    expected_tier: str,
    expected_days: int,
) -> None:
    cfg = BackupConfig(
        retention=RetentionConfig(timezone=tz_name),
        target=FilesystemTargetConfig(path=tmp_path / "bk"),
    )
    results = run_backup(cfg, datasets=["default"], now=local_dt, dry_run=True)
    assert len(results) == 1
    res = results[0]
    assert res.manifest.tier == expected_tier
    assert f"_{expected_tier}_" in res.payload_key and res.payload_key.endswith(".nq.zst")
    # created_at stays conservatively backdated by 1 minute relative to started_at.
    started = datetime.fromisoformat(res.manifest.started_at.replace("Z", "+00:00"))
    created = datetime.fromisoformat(res.manifest.created_at.replace("Z", "+00:00"))
    retain_until = datetime.fromisoformat(res.manifest.retain_until.replace("Z", "+00:00"))
    assert int((started - created).total_seconds()) == 60
    assert (retain_until - started).days == expected_days


def test_env_backup_tier_resolved_in_load_backup_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_backup_config(
        env={"PGFUSEKI_BACKUP_TIER": "monthly"},
        cli_overrides={"target_dir": str(tmp_path)},
    )
    assert cfg.retention.default_tier == "monthly"
    # Even if env var is cleared after config load, run_backup honors cfg.retention.default_tier.
    monkeypatch.delenv("PGFUSEKI_BACKUP_TIER", raising=False)
    res = run_backup(cfg, datasets=["default"], now=datetime(2026, 6, 10, 12, 0, 0, tzinfo=UTC), dry_run=True)[0]
    assert res.manifest.tier == "monthly"


# ── #175 (F03), #176 (F04), #179 (F16): Cold Restore Safety, Lock & Readiness ─


def _seed_local_backup(tmp_path: Path) -> BackupConfig:
    """Create a real verified backup in `tmp_path/backups` via StreamingBackupEncoder."""
    from perfectly_good_fuseki.backup import FilesystemBackupTarget, PutObjectMetadata, StreamingBackupEncoder
    from perfectly_good_fuseki.backup.manifest import (
        MANIFEST_SCHEMA_VERSION,
        BackupManifest,
        build_payload_key,
        format_utc_iso,
        manifest_key_for_payload,
    )

    store_dir = tmp_path / "backups"
    target = FilesystemBackupTarget(store_dir)
    pipe = PipelineConfig(compression="zstd", compression_level=3)
    enc = StreamingBackupEncoder(pipe)
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    payload_key = build_payload_key("default", now, "daily", "zstd")
    meta = PutObjectMetadata(content_type="application/zstd", tier="daily", dataset="default")
    target.put_stream(payload_key, enc.encode([SAMPLE_NQ]), meta)
    stats = enc.stats
    manifest = BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        dataset="default",
        created_at=format_utc_iso(now),
        tier="daily",
        source_mode="http-stream",
        format="n-quads",
        compression="zstd",
        compression_level=3,
        encryption="none",
        plaintext_sha256=stats.plaintext_sha256,
        payload_sha256=stats.payload_sha256,
        plaintext_bytes=stats.plaintext_bytes,
        payload_bytes=stats.payload_bytes,
        quad_count=stats.quad_count,
        fuseki_version="6.4.0",
        retain_until=format_utc_iso(now),
        payload_key=payload_key,
    )
    target.put_bytes(
        manifest_key_for_payload(payload_key),
        manifest.to_json_bytes(),
        PutObjectMetadata(content_type="application/json", tier="daily", dataset="default"),
    )
    return BackupConfig(
        source=FusekiSourceConfig(data_volume="fuseki-test-vol", image="pgfuseki:test"),
        target=FilesystemTargetConfig(path=store_dir),
    )


def test_cold_restore_rejects_active_volume_consumer_when_container_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _seed_local_backup(tmp_path)
    monkeypatch.setattr(backup_engine, "detect_runtime", lambda _r=None: "docker")
    monkeypatch.setattr(backup_engine, "containers_using_mount", lambda **kw: ["fuseki-live"])

    with pytest.raises(RestoreError, match="currently mounted by running container"):
        run_restore(cfg, mode="cold", data_volume="fuseki-test-vol", image="pgfuseki:test")


def test_cold_restore_skips_restart_on_dirty_swap_and_restarts_on_clean_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _seed_local_backup(tmp_path)
    monkeypatch.setattr(backup_engine, "detect_runtime", lambda _r=None: "docker")
    monkeypatch.setattr(backup_engine, "containers_using_mount", lambda **kw: [])
    monkeypatch.setattr(backup_engine, "container_running", lambda _n, runtime=None: True)

    cmds: list[list[str]] = []
    monkeypatch.setattr(
        backup_engine,
        "run_cmd",
        lambda cmd, **kw: cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    # 1. Dirty swap (exit 22 / RESTORE_SWAP_STATUS=dirty) -> MUST NOT restart Fuseki!
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 22, b"", b"RESTORE_SWAP_STATUS=dirty\nRESTORE_PREV_ROOT=/fuseki/data/.restore-prev-abc\n"
        ),
    )
    with pytest.raises(RestoreError, match="RESTORE_SWAP_STATUS=dirty"):
        run_restore(
            cfg, mode="cold", container_name="fuseki-live", data_volume="fuseki-test-vol", image="pgfuseki:test"
        )
    assert ["docker", "stop", "fuseki-live"] in cmds
    assert ["docker", "start", "fuseki-live"] not in cmds

    # 2. Clean rollback (exit 21 / RESTORE_SWAP_STATUS=rolled_back) -> restarts original Fuseki cleanly!
    cmds.clear()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 21, b"", b"RESTORE_SWAP_STATUS=rolled_back\n"),
    )
    with pytest.raises(RestoreError, match="RESTORE_SWAP_STATUS=rolled_back"):
        run_restore(
            cfg, mode="cold", container_name="fuseki-live", data_volume="fuseki-test-vol", image="pgfuseki:test"
        )
    assert ["docker", "stop", "fuseki-live"] in cmds
    assert ["docker", "start", "fuseki-live"] in cmds


def test_cold_restore_fails_when_restarted_container_never_becomes_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _seed_local_backup(tmp_path)
    monkeypatch.setattr(backup_engine, "detect_runtime", lambda _r=None: "docker")
    monkeypatch.setattr(backup_engine, "containers_using_mount", lambda **kw: [])
    monkeypatch.setattr(backup_engine, "container_running", lambda _n, runtime=None: True)
    monkeypatch.setattr(
        backup_engine,
        "run_cmd",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, b"RESTORE_HAS_LUCENE=true\n", b""),
    )
    monkeypatch.setattr(
        backup_engine,
        "wait_for_container_ready",
        lambda _name, **kw: (False, "container 'fuseki-live' is not running (status=exited, exit_code=1)"),
    )

    with pytest.raises(RestoreError, match="failed readiness verification"):
        run_restore(
            cfg, mode="cold", container_name="fuseki-live", data_volume="fuseki-test-vol", image="pgfuseki:test"
        )


def test_containers_using_mount_and_wait_for_container_ready_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_data = tmp_path / "data"
    host_data.mkdir()

    inspect_docs = [
        {
            "Name": "/fuseki-a",
            "Mounts": [{"Type": "volume", "Name": "vol-1", "Source": "/var/lib/vol-1"}],
        },
        {
            "Name": "/fuseki-b",
            "Mounts": [{"Type": "bind", "Name": "", "Source": str(host_data)}],
        },
    ]

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-q"]:
            return subprocess.CompletedProcess(cmd, 0, "id1\nid2\n", "")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(inspect_docs), "")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(cmd, 0, "2026-12-24T12:00:00Z", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(container, "detect_runtime", lambda _r=None: "docker")
    monkeypatch.setattr(container, "run_cmd", fake_run)

    assert container.containers_using_mount(volume_name="vol-1", runtime="docker") == ["fuseki-a"]
    assert container.containers_using_mount(volume_name="vol-1", exclude_container="fuseki-a", runtime="docker") == []
    assert container.containers_using_mount(host_dir=host_data, runtime="docker") == ["fuseki-b"]

    # HTTPS container with zero published host ports uses in-container curl probe cleanly.
    monkeypatch.setattr(
        container,
        "container_info",
        lambda _n, runtime=None: {
            "State": {"Running": True, "Status": "running"},
            "Config": {"Env": ["ENABLE_TLS=true", "TLS_PORT=8443"]},
            "NetworkSettings": {"Ports": {}},
        },
    )
    ok, detail = container.wait_for_container_ready("fuseki-tls", runtime="docker", timeout=5.0)
    assert ok is True
    assert "https://127.0.0.1:8443/$/ping" in detail

    # Exited container fails immediately without waiting for timeout.
    monkeypatch.setattr(
        container,
        "container_info",
        lambda _n, runtime=None: {
            "State": {"Running": False, "Status": "exited", "ExitCode": 137},
            "Config": {"Env": []},
            "NetworkSettings": {"Ports": {}},
        },
    )
    ok2, reason = container.wait_for_container_ready("fuseki-dead", runtime="docker", timeout=30.0)
    assert ok2 is False
    assert "exit_code=137" in reason
