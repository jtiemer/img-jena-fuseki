"""Opt-in non-WORM retention pruning and S3 Lifecycle policy JSON generation (#33)."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from perfectly_good_fuseki.backup.config import BackupConfig, RetentionConfig, RetentionTier, validate_prefix
from perfectly_good_fuseki.backup.engine import emit_log
from perfectly_good_fuseki.backup.manifest import ManifestError
from perfectly_good_fuseki.backup.pipeline import PipelineError, decode_and_verify_stream
from perfectly_good_fuseki.backup.targets import (
    BackupEntry,
    BackupTarget,
    FilesystemBackupTarget,
    TargetError,
    create_target,
)


@runtime_checkable
class PrunableTarget(BackupTarget, Protocol):
    """Non-WORM target capable of deleting expired backup objects (intentionally separate from `BackupTarget`)."""

    def delete_object(self, key: str) -> None: ...


@dataclass(frozen=True)
class PruneDecision:
    """Retention evaluation result for a single backup entry."""

    entry: BackupEntry
    action: str  # "keep" | "prune"
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "dataset": self.entry.manifest.dataset,
            "tier": self.entry.manifest.tier,
            "created_at": self.entry.manifest.created_at,
            "manifest_key": self.entry.manifest_key,
            "payload_key": self.entry.payload_key,
            "payload_bytes": self.entry.manifest.payload_bytes,
        }


@dataclass(frozen=True)
class PruneResult:
    """Summary of a `prune_backups` execution."""

    dry_run: bool
    kept: tuple[PruneDecision, ...]
    pruned: tuple[PruneDecision, ...]
    bytes_reclaimed: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "kept_count": len(self.kept),
            "pruned_count": len(self.pruned),
            "bytes_reclaimed": self.bytes_reclaimed,
            "pruned": [d.as_dict() for d in self.pruned],
            "kept": [d.as_dict() for d in self.kept],
        }


def _extract_prefix_scope(entry: BackupEntry) -> str:
    """Extract the storage prefix preceding `<dataset>/<YYYY>/<MM>/<DD>/` so independent prefixes stay isolated."""
    ds = re.escape(entry.manifest.dataset)
    match = re.match(rf"^(?:(?P<prefix>.+)/)?{ds}/\d{{4}}/\d{{2}}/\d{{2}}/", entry.manifest_key)
    if match and match.group("prefix"):
        return match.group("prefix")
    return ""


def plan_prune(
    entries: list[BackupEntry],
    retention: RetentionConfig,
    *,
    now: datetime | None = None,
    usable_manifest_keys: set[str] | None = None,
) -> tuple[list[PruneDecision], list[PruneDecision]]:
    """Evaluate GFS retention rules against discovered manifests and return `(kept, pruned)` decisions.

    Enforces `retention.min_keep_per_dataset >= 1` unconditionally per `(prefix, dataset)` scope.
    When `usable_manifest_keys` is provided, manifests whose payloads are missing, truncated, or
    fail verification are excluded from counting toward `min_keep_per_dataset` and `keep_count`
    so broken backups can never displace valid older snapshots (#181).
    """
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    tier_map: dict[str, RetentionTier] = {t.name: t for t in retention.tiers}

    by_scope: dict[tuple[str, str], list[BackupEntry]] = {}
    for entry in entries:
        scope_key = (_extract_prefix_scope(entry), entry.manifest.dataset)
        by_scope.setdefault(scope_key, []).append(entry)

    kept: list[PruneDecision] = []
    pruned: list[PruneDecision] = []

    for scope_key in sorted(by_scope):
        ds_entries = sorted(
            by_scope[scope_key],
            key=lambda e: (e.manifest.created_at_dt, e.manifest_key),
            reverse=True,
        )
        usable_seen = 0
        tier_counts: dict[str, int] = {}
        for entry in ds_entries:
            if usable_manifest_keys is not None and entry.manifest_key not in usable_manifest_keys:
                kept.append(PruneDecision(entry=entry, action="keep", reason="unusable_payload_excluded_from_floor"))
                continue

            usable_rank = usable_seen
            usable_seen += 1
            tier_name = entry.manifest.tier
            tier_rank = tier_counts.get(tier_name, 0)
            tier_counts[tier_name] = tier_rank + 1

            # Unconditional per-(prefix, dataset) safety floor: never prune the newest usable backups.
            if usable_rank < retention.min_keep_per_dataset:
                kept.append(PruneDecision(entry=entry, action="keep", reason="min_keep_per_dataset_floor"))
                continue

            tier = tier_map.get(tier_name)
            if tier is None:
                kept.append(PruneDecision(entry=entry, action="keep", reason="unknown_tier_protected"))
                continue

            age = now_utc - entry.manifest.created_at_dt
            expired_age = age > timedelta(days=tier.retain_days)
            exceeded_count = tier.keep_count is not None and tier_rank >= tier.keep_count

            if expired_age and exceeded_count:
                pruned.append(PruneDecision(entry=entry, action="prune", reason="expired_age_and_keep_count"))
            elif expired_age:
                pruned.append(PruneDecision(entry=entry, action="prune", reason="expired_age"))
            elif exceeded_count:
                pruned.append(PruneDecision(entry=entry, action="prune", reason="exceeded_keep_count"))
            else:
                kept.append(PruneDecision(entry=entry, action="keep", reason="within_retention"))

    return kept, pruned


def prune_backups(
    cfg: BackupConfig,
    *,
    target: BackupTarget | None = None,
    dataset: str | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    verify: bool = False,
) -> PruneResult:
    """Prune expired backups on non-WORM targets according to `cfg.retention`."""
    eff_target = target if target is not None else create_target(cfg.target)
    if not isinstance(eff_target, PrunableTarget):
        raise TargetError(
            f"client-side prune is not supported for target type {eff_target.target_type!r} "
            "(for S3 WORM buckets, generate and apply an S3 Lifecycle policy via `pgfuseki data lifecycle-policy`)"
        )

    entries = eff_target.list_manifests(dataset=dataset)
    usable_manifest_keys: set[str] | None = None
    if verify:
        usable_manifest_keys = set()
        for entry in entries:
            try:
                decode_and_verify_stream(
                    eff_target.get_stream(entry.payload_key, chunk_size=cfg.pipeline.chunk_size),
                    entry.manifest,
                    sink=None,
                    pipeline=cfg.pipeline,
                )
            except (TargetError, PipelineError, ManifestError, OSError) as exc:
                emit_log(
                    cfg.log_format,
                    "WARNING",
                    "prune.unusable_payload",
                    dataset=entry.manifest.dataset,
                    manifest_key=entry.manifest_key,
                    payload_key=entry.payload_key,
                    reason=str(exc),
                )
            else:
                usable_manifest_keys.add(entry.manifest_key)
    elif isinstance(eff_target, FilesystemBackupTarget):
        usable_manifest_keys = set()
        for entry in entries:
            if eff_target.payload_is_usable(entry):
                usable_manifest_keys.add(entry.manifest_key)
            else:
                emit_log(
                    cfg.log_format,
                    "WARNING",
                    "prune.unusable_payload",
                    dataset=entry.manifest.dataset,
                    manifest_key=entry.manifest_key,
                    payload_key=entry.payload_key,
                    reason="payload missing or size mismatch",
                )

    kept, pruned = plan_prune(entries, cfg.retention, now=now, usable_manifest_keys=usable_manifest_keys)

    bytes_reclaimed = 0
    for decision in pruned:
        bytes_reclaimed += decision.entry.manifest.payload_bytes
        if not dry_run:
            # Delete manifest first so an interrupted prune never leaves a manifest pointing to a missing payload.
            eff_target.delete_object(decision.entry.manifest_key)
            eff_target.delete_object(decision.entry.payload_key)

    emit_log(
        cfg.log_format,
        "INFO",
        "prune.complete",
        target_type=eff_target.target_type,
        dataset=dataset or "all",
        kept=len(kept),
        pruned=len(pruned),
        bytes_reclaimed=bytes_reclaimed,
        dry_run=dry_run,
    )
    return PruneResult(
        dry_run=dry_run,
        kept=tuple(kept),
        pruned=tuple(pruned),
        bytes_reclaimed=bytes_reclaimed,
    )


def generate_s3_lifecycle_policy(
    retention: RetentionConfig,
    *,
    prefix: str = "",
    abort_incomplete_multipart_days: int = 7,
) -> dict[str, Any]:
    """Generate an AWS S3 `PutBucketLifecycleConfiguration` policy JSON dict from `retention.tiers`."""
    if abort_incomplete_multipart_days < 1:
        raise ValueError("abort_incomplete_multipart_days must be >= 1")
    clean_prefix = validate_prefix(prefix)
    prefix_filter = f"{clean_prefix}/" if clean_prefix else ""

    rules: list[dict[str, Any]] = [
        {
            "ID": "pgfuseki-abort-incomplete-multipart",
            "Status": "Enabled",
            "Filter": {"Prefix": prefix_filter},
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": abort_incomplete_multipart_days},
        }
    ]

    for tier in retention.tiers:
        # Add +1 day buffer when Object Lock is enabled so Lifecycle expiry never races RetainUntilDate.
        expiry_days = tier.retain_days + (1 if tier.lock_mode != "NONE" else 0)
        tag_filter = {"Key": "tier", "Value": tier.name}
        rule_filter: dict[str, Any] = (
            {"And": {"Prefix": prefix_filter, "Tags": [tag_filter]}} if prefix_filter else {"Tag": tag_filter}
        )
        rules.append(
            {
                "ID": f"pgfuseki-tier-{tier.name}",
                "Status": "Enabled",
                "Filter": rule_filter,
                "Expiration": {"Days": expiry_days},
                "NoncurrentVersionExpiration": {"NoncurrentDays": expiry_days},
            }
        )

    return {"Rules": rules}


def generate_azure_lifecycle_policy(
    retention: RetentionConfig,
    *,
    container: str = "backups",
    prefix: str = "",
) -> dict[str, Any]:
    """Generate an Azure Storage Blob Management Policy JSON dict from `retention.tiers`.

    Uses `blobIndexMatch` on `tier == <tier.name>` plus container/prefix filter so Azure Storage
    automatically expires unlocked blobs after their GFS retention window without granting delete
    permissions to the backup runner.
    """
    clean_prefix = validate_prefix(prefix)
    prefix_match = f"{container}/{clean_prefix}/" if clean_prefix else f"{container}/"
    rules: list[dict[str, Any]] = []
    for tier in retention.tiers:
        expiry_days = tier.retain_days + (1 if tier.lock_mode != "NONE" else 0)
        rules.append(
            {
                "enabled": True,
                "name": f"pgfuseki-tier-{tier.name}",
                "type": "Lifecycle",
                "definition": {
                    "filters": {
                        "blobTypes": ["blockBlob"],
                        "prefixMatch": [prefix_match],
                        "blobIndexMatch": [{"name": "tier", "op": "==", "value": tier.name}],
                    },
                    "actions": {
                        "baseBlob": {"delete": {"daysAfterModificationGreaterThan": expiry_days}},
                        "version": {"delete": {"daysAfterCreationGreaterThan": expiry_days}},
                    },
                },
            }
        )
    return {"rules": rules}
