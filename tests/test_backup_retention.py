"""Offline unit tests for non-WORM retention pruning and S3 Lifecycle policy JSON generation (#33)."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from perfectly_good_fuseki.backup import (
    MANIFEST_SCHEMA_VERSION,
    BackupConfig,
    BackupManifest,
    FilesystemBackupTarget,
    FilesystemTargetConfig,
    PutObjectMetadata,
    RetentionConfig,
    RetentionTier,
    S3BackupTarget,
    S3TargetConfig,
    TargetError,
    build_payload_key,
    generate_s3_lifecycle_policy,
    list_backups,
    manifest_key_for_payload,
    prune_backups,
)
from perfectly_good_fuseki.backup.manifest import format_utc_iso
from perfectly_good_fuseki.cli import main


def _seed_fs_backup(
    target: FilesystemBackupTarget,
    *,
    dataset: str,
    tier: str,
    created_at: datetime,
    payload: bytes = b"compressed-zstd-payload",
) -> tuple[str, str]:
    payload_key = build_payload_key(dataset, created_at, tier, "zstd", prefix=target.prefix)
    manifest_key = manifest_key_for_payload(payload_key)
    meta = PutObjectMetadata(content_type="application/zstd", tier=tier, dataset=dataset)
    target.put_bytes(payload_key, payload, meta)
    manifest = BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        dataset=dataset,
        created_at=format_utc_iso(created_at),
        tier=tier,
        source_mode="http-stream",
        format="n-quads",
        compression="zstd",
        compression_level=6,
        encryption="none",
        plaintext_sha256="a" * 64,
        payload_sha256="b" * 64,
        plaintext_bytes=100,
        payload_bytes=len(payload),
        quad_count=5,
        fuseki_version="6.4.0",
        retain_until=format_utc_iso(created_at + timedelta(days=7)),
        payload_key=payload_key,
    )
    target.put_bytes(
        manifest_key,
        manifest.to_json_bytes(),
        PutObjectMetadata(content_type="application/json", tier=tier, dataset=dataset),
    )
    return payload_key, manifest_key


def test_prune_enforces_gfs_age_count_and_min_keep_floor(tmp_path: Path) -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    target = FilesystemBackupTarget(tmp_path, prefix="prod")
    retention = RetentionConfig(
        timezone="UTC",
        min_keep_per_dataset=2,
        tiers=(
            RetentionTier(name="weekly", match="weekday=sun", retain_days=28, keep_count=2),
            RetentionTier(name="daily", match="always", retain_days=7, keep_count=2),
        ),
    )
    cfg = BackupConfig(
        retention=retention,
        target=FilesystemTargetConfig(path=tmp_path, prefix="prod"),
    )

    # Dataset "default":
    # - 4 daily backups: 1d & 2d ago (keep), 3d ago (exceeds keep_count=2 -> prune), 10d ago (expired_age -> prune)
    # - 2 weekly backups: 14d ago (keep), 35d ago (expired_age -> prune)
    # - 1 unknown-tier backup: 90d ago (unknown_tier_protected -> keep)
    _seed_fs_backup(target, dataset="default", tier="daily", created_at=now - timedelta(days=1))
    _seed_fs_backup(target, dataset="default", tier="daily", created_at=now - timedelta(days=2))
    _seed_fs_backup(target, dataset="default", tier="daily", created_at=now - timedelta(days=3))
    _seed_fs_backup(target, dataset="default", tier="daily", created_at=now - timedelta(days=10))
    _seed_fs_backup(target, dataset="default", tier="weekly", created_at=now - timedelta(days=14))
    _seed_fs_backup(target, dataset="default", tier="weekly", created_at=now - timedelta(days=35))
    _seed_fs_backup(target, dataset="default", tier="ad-hoc", created_at=now - timedelta(days=90))

    # Dataset "archive": ALL 2 backups are expired (> 7d), but min_keep_per_dataset=2 MUST protect both!
    _seed_fs_backup(target, dataset="archive", tier="daily", created_at=now - timedelta(days=20))
    _seed_fs_backup(target, dataset="archive", tier="daily", created_at=now - timedelta(days=40))

    # Dry-run must plan 3 deletions without touching disk.
    dry = prune_backups(cfg, now=now, dry_run=True)
    assert dry.dry_run is True
    assert len(dry.pruned) == 3
    assert len(dry.kept) == 6
    assert len(list_backups(cfg)) == 9

    # Real prune removes exactly the 3 expired/excess backups and preserves the archive floor + unknown tier.
    real = prune_backups(cfg, now=now, dry_run=False)
    assert real.dry_run is False
    assert len(real.pruned) == 3
    assert real.bytes_reclaimed == 3 * len(b"compressed-zstd-payload")
    assert len(list_backups(cfg, dataset="default")) == 4
    assert len(list_backups(cfg, dataset="archive")) == 2

    # Second prune with nothing expired exits cleanly with 0 deletions.
    noop = prune_backups(cfg, now=now, dry_run=False)
    assert len(noop.pruned) == 0
    assert noop.bytes_reclaimed == 0


def test_prune_rejects_s3_worm_target_fail_closed() -> None:
    s3_cfg = S3TargetConfig(bucket="worm-bucket", prefix="prod")
    cfg = BackupConfig(target=s3_cfg)
    s3_target = S3BackupTarget(s3_cfg, client=object())
    with pytest.raises(TargetError, match="client-side prune is not supported.*lifecycle-policy"):
        prune_backups(cfg, target=s3_target)


def test_generate_s3_lifecycle_policy_from_retention_tiers() -> None:
    retention = RetentionConfig(
        timezone="UTC",
        tiers=(
            RetentionTier(name="yearly", match="month_day=01-01", retain_days=365, lock_mode="COMPLIANCE"),
            RetentionTier(name="daily", match="always", retain_days=7, lock_mode="NONE"),
        ),
    )

    policy_prefixed = generate_s3_lifecycle_policy(retention, prefix="prod/fuseki", abort_incomplete_multipart_days=5)
    rules = policy_prefixed["Rules"]
    assert len(rules) == 3
    assert rules[0] == {
        "ID": "pgfuseki-abort-incomplete-multipart",
        "Status": "Enabled",
        "Filter": {"Prefix": "prod/fuseki/"},
        "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 5},
    }
    # COMPLIANCE tier gets +1 day buffer (366) so Lifecycle never races RetainUntilDate.
    assert rules[1]["ID"] == "pgfuseki-tier-yearly"
    assert rules[1]["Filter"] == {"And": {"Prefix": "prod/fuseki/", "Tags": [{"Key": "tier", "Value": "yearly"}]}}
    assert rules[1]["Expiration"] == {"Days": 366}
    assert rules[1]["NoncurrentVersionExpiration"] == {"NoncurrentDays": 366}

    # Unlocked tier uses exact retain_days (7).
    assert rules[2]["ID"] == "pgfuseki-tier-daily"
    assert rules[2]["Expiration"] == {"Days": 7}

    # Empty prefix uses direct `Tag` filter (valid AWS S3 Lifecycle schema).
    policy_root = generate_s3_lifecycle_policy(retention, prefix="")
    assert policy_root["Rules"][1]["Filter"] == {"Tag": {"Key": "tier", "Value": "yearly"}}


def test_cli_data_prune_and_lifecycle_policy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # CLI data prune on empty target exits 0 cleanly.
    rc_prune = main(["data", "prune", "--target-dir", str(tmp_path / "empty"), "--dry-run", "--json"])
    assert rc_prune == 0
    prune_out = json.loads(capsys.readouterr().out)
    assert prune_out["dry_run"] is True
    assert prune_out["pruned_count"] == 0

    # CLI data lifecycle-policy writes valid JSON to stdout and to --output file.
    out_file = tmp_path / "s3-lifecycle.json"
    rc_lc = main(["data", "lifecycle-policy", "--target-prefix", "cluster-a", "--output", str(out_file)])
    assert rc_lc == 0
    capsys.readouterr()
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(written["Rules"]) == 5  # 1 multipart abort + 4 default GFS tiers
    assert written["Rules"][0]["Filter"] == {"Prefix": "cluster-a/"}
