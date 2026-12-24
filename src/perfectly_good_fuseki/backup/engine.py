"""Core backup, verification, listing, and atomic cold/live restore orchestration engine."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from perfectly_good_fuseki.backup.config import (
    BackupConfig,
    BackupConfigError,
    LogFormat,
    SecretRef,
    resolve_tier,
    sanitize_source_host,
    validate_dataset_name,
)
from perfectly_good_fuseki.backup.manifest import (
    COMPRESSION_CONTENT_TYPES,
    MANIFEST_SCHEMA_VERSION,
    BackupManifest,
    build_payload_key,
    format_utc_iso,
    manifest_key_for_payload,
)
from perfectly_good_fuseki.backup.pipeline import (
    DecodeStats,
    StreamingBackupEncoder,
    decode_and_verify_stream,
)
from perfectly_good_fuseki.backup.sources import (
    discover_datasets,
    fetch_fuseki_version,
    put_live_nquads,
    stream_admin_api_nquads,
    stream_http_nquads,
    stream_offline_tdb2_nquads,
)
from perfectly_good_fuseki.backup.targets import (
    BackupEntry,
    BackupTarget,
    PutObjectMetadata,
    TargetError,
    create_target,
)
from perfectly_good_fuseki.common import format_cmd, run_cmd
from perfectly_good_fuseki.container import (
    container_running,
    containers_using_mount,
    detect_runtime,
    wait_for_container_ready,
)

type RestoreMode = Literal["cold", "live"]
RPO_BACKDATE_DELTA = timedelta(minutes=1)

_COLD_RESTORE_SCRIPT = r"""set -eu
umask 077

DS="$1"
STAGE_ID="$2"
DATA_DIR="/fuseki/data"
LOCK_FILE="${DATA_DIR}/.pgfuseki-restore-${DS}.lock"
STAGE_ROOT="${DATA_DIR}/.restore-stage-${STAGE_ID}"
PREV_ROOT="${DATA_DIR}/.restore-prev-${STAGE_ID}"
STAGE_TDB="${STAGE_ROOT}/${DS}"
STAGE_LUCENE="${STAGE_ROOT}/${DS}-lucene"
INPUT_NQ="${STAGE_ROOT}/backup.nq"
LIVE_TDB="${DATA_DIR}/${DS}"
LIVE_LUCENE="${DATA_DIR}/${DS}-lucene"
RESTORE_CFG="/tmp/restore-config-${STAGE_ID}.ttl"

cleanup_stage() {
    rm -rf "${STAGE_ROOT}" "${RESTORE_CFG}"
}
trap cleanup_stage EXIT

# 0. Acquire exclusive dataset restore lock and verify no live JVM holds TDB2 tdb.lock.
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
    echo "ERROR: another restore is already in progress for dataset '${DS}' (${LOCK_FILE})" >&2
    echo "RESTORE_SWAP_STATUS=untouched" >&2
    exit 20
fi

if [ -d "${LIVE_TDB}" ]; then
    for tdb_lock in "${LIVE_TDB}/tdb.lock" "${LIVE_TDB}"/Data-*/tdb.lock; do
        [ -f "${tdb_lock}" ] || continue
        if ! flock -n "${tdb_lock}" true 2>/dev/null; then
            echo "ERROR: active TDB2 writer holds lock on ${tdb_lock}; stop Fuseki before cold restore" >&2
            echo "RESTORE_SWAP_STATUS=untouched" >&2
            exit 20
        fi
    done
fi

mkdir -p "${STAGE_ROOT}"
cat > "${INPUT_NQ}"

# 1. Bulk-load verified N-Quads into a clean staging TDB2 directory.
tdb2.tdbloader --loc="${STAGE_TDB}" "${INPUT_NQ}"
rm -f "${INPUT_NQ}"

# 2. Structurally resolve assembler & rebuild Apache Lucene index into staging when TextDataset is configured.
HAS_LUCENE="false"
if [ -f /fuseki/config/config.ttl ]; then
    ASM_OUT=$("${JAVA_HOME:-/custom-jre}/bin/java" \
        -cp /fuseki/app/pgfuseki-shiro-auth.jar:/fuseki/app/fuseki-server.jar \
        io.github.jtiemer.pgfuseki.config.AssemblerStagingTool \
        --config /fuseki/config/config.ttl \
        --dataset "${DS}" \
        --tdb-dir "${STAGE_TDB}" \
        --lucene-dir "${STAGE_LUCENE}" \
        --out "${RESTORE_CFG}")
    if printf '%s\n' "${ASM_OUT}" | grep -qx 'HAS_LUCENE=true'; then
        HAS_LUCENE="true"
        mkdir -p "${STAGE_LUCENE}"
        "${JAVA_HOME:-/custom-jre}/bin/java" \
            -cp /fuseki/app/fuseki-server.jar jena.textindexer --desc="${RESTORE_CFG}"
    fi
fi

# 3. Guarded swap on the same persistent filesystem with full rollback tracking.
mkdir -p "${PREV_ROOT}"
rollback() {
    echo "ERROR: restore swap failed; attempting rollback from ${PREV_ROOT}" >&2
    rb_ok=1
    rm -rf "${LIVE_TDB}" "${LIVE_LUCENE}" || rb_ok=0
    if [ -d "${PREV_ROOT}/${DS}" ]; then
        mv "${PREV_ROOT}/${DS}" "${LIVE_TDB}" || rb_ok=0
    fi
    if [ -d "${PREV_ROOT}/${DS}-lucene" ]; then
        mv "${PREV_ROOT}/${DS}-lucene" "${LIVE_LUCENE}" || rb_ok=0
    fi
    if [ "${rb_ok}" -eq 1 ]; then
        rm -rf "${PREV_ROOT}"
        echo "RESTORE_SWAP_STATUS=rolled_back" >&2
        exit 21
    fi
    echo "ERROR: rollback incomplete; previous dataset state preserved under ${PREV_ROOT}" >&2
    echo "RESTORE_SWAP_STATUS=dirty" >&2
    echo "RESTORE_PREV_ROOT=${PREV_ROOT}" >&2
    exit 22
}

if [ -d "${LIVE_TDB}" ]; then
    if ! mv "${LIVE_TDB}" "${PREV_ROOT}/${DS}"; then
        rollback
    fi
fi
if [ -d "${LIVE_LUCENE}" ]; then
    if ! mv "${LIVE_LUCENE}" "${PREV_ROOT}/${DS}-lucene"; then
        rollback
    fi
fi

if ! mv "${STAGE_TDB}" "${LIVE_TDB}"; then
    rollback
fi
if [ "${HAS_LUCENE}" = "true" ] && [ -d "${STAGE_LUCENE}" ]; then
    if ! mv "${STAGE_LUCENE}" "${LIVE_LUCENE}"; then
        rollback
    fi
fi

rm -rf "${PREV_ROOT}"
echo "RESTORE_HAS_LUCENE=${HAS_LUCENE}"
"""


class RestoreError(RuntimeError):
    """Raised when a cold or live restore operation fails or violates safety guards."""


@dataclass(frozen=True)
class BackupResult:
    """Result record returned for each backed-up dataset."""

    dataset: str
    payload_key: str
    manifest_key: str
    manifest: BackupManifest
    target_type: str
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "payload_key": self.payload_key,
            "manifest_key": self.manifest_key,
            "target_type": self.target_type,
            "dry_run": self.dry_run,
            "manifest": self.manifest.as_dict(),
        }


@dataclass(frozen=True)
class VerifyResult:
    """Result record returned by `verify_backup`."""

    manifest_key: str
    payload_key: str
    manifest: BackupManifest
    stats: DecodeStats

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified": True,
            "manifest_key": self.manifest_key,
            "payload_key": self.payload_key,
            "dataset": self.manifest.dataset,
            "tier": self.manifest.tier,
            "plaintext_sha256": self.stats.plaintext_sha256,
            "payload_sha256": self.stats.payload_sha256,
            "plaintext_bytes": self.stats.plaintext_bytes,
            "payload_bytes": self.stats.payload_bytes,
            "quad_count": self.manifest.quad_count,
        }


@dataclass(frozen=True)
class RestoreResult:
    """Result record returned by `run_restore`."""

    mode: RestoreMode
    manifest_key: str
    payload_key: str
    source_dataset: str
    target_dataset: str
    stats: DecodeStats
    lucene_rebuilt: bool
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "restored": not self.dry_run,
            "dry_run": self.dry_run,
            "mode": self.mode,
            "manifest_key": self.manifest_key,
            "payload_key": self.payload_key,
            "source_dataset": self.source_dataset,
            "target_dataset": self.target_dataset,
            "plaintext_sha256": self.stats.plaintext_sha256,
            "payload_sha256": self.stats.payload_sha256,
            "plaintext_bytes": self.stats.plaintext_bytes,
            "payload_bytes": self.stats.payload_bytes,
            "lucene_rebuilt": self.lucene_rebuilt,
        }


def _sanitize_log_fields(fields: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, val in fields.items():
        lowered = key.lower()
        if any(secret_word in lowered for secret_word in ("password", "secret", "token", "authorization")):
            sanitized[key] = "***"
        else:
            sanitized[key] = val
    return sanitized


def emit_log(log_format: LogFormat, level: str, event: str, **fields: Any) -> None:
    """Emit structured single-line JSON (matching `ConsoleJson`) or concise text log to stderr."""
    clean = _sanitize_log_fields(fields)
    if log_format == "json":
        record = {
            "timestamp": format_utc_iso(datetime.now(UTC)),
            "level": level.upper(),
            "logger": "pgfuseki.backup",
            "event": event,
            **clean,
        }
        print(json.dumps(record, default=str), file=sys.stderr)
    else:
        detail = " ".join(f"{k}={v}" for k, v in clean.items())
        suffix = f" ({detail})" if detail else ""
        print(f"[backup:{level.lower()}] {event}{suffix}", file=sys.stderr)


def _resolve_backup_entry(
    target: BackupTarget,
    *,
    manifest_key: str | None = None,
    dataset: str | None = None,
) -> BackupEntry:
    if manifest_key is not None:
        raw = target.get_bytes(manifest_key)
        fallback_payload = manifest_key.removesuffix(".manifest.json")
        manifest = BackupManifest.from_json_bytes(raw, fallback_payload_key=fallback_payload)
        payload_key = manifest.payload_key or fallback_payload
        return BackupEntry(manifest_key=manifest_key, payload_key=payload_key, manifest=manifest)

    entries = target.list_manifests(dataset=dataset)
    if not entries:
        scope = f" for dataset {dataset!r}" if dataset else ""
        raise TargetError(f"no backup manifests found{scope} in target ({target.target_type})")
    return entries[0]


def run_backup(
    cfg: BackupConfig,
    *,
    target: BackupTarget | None = None,
    datasets: list[str] | None = None,
    explicit_tier: str | None = None,
    now: datetime | None = None,
    runtime: str | None = None,
    image: str | None = None,
    dry_run: bool = False,
) -> list[BackupResult]:
    """Execute a streaming backup for one or more datasets and write verified JSON manifests."""
    eff_target: BackupTarget | None = target if target is not None else (None if dry_run else create_target(cfg.target))
    eff_target_type = eff_target.target_type if eff_target is not None else cfg.target.type
    eff_target_prefix = eff_target.prefix if eff_target is not None else cfg.target.prefix
    eff_tier = explicit_tier if explicit_tier is not None else cfg.retention.default_tier
    raw_host = cfg.source.source_host or socket.gethostname() or "unknown"
    eff_host = sanitize_source_host(raw_host)

    if datasets:
        target_datasets = [validate_dataset_name(d) for d in datasets]
    elif cfg.source.all_datasets:
        target_datasets = discover_datasets(cfg.source)
    else:
        target_datasets = list(cfg.source.datasets)

    fuseki_version = "unknown" if dry_run else fetch_fuseki_version(cfg.source)
    results: list[BackupResult] = []

    for ds in target_datasets:
        # Capture per-dataset start time right before opening the MVCC read transaction.
        # Classify retention tier & retain_until from actual start time (so midnight cron runs
        # on Jan 1 / 1st of month / Sunday classify accurately), while conservatively backdating
        # created_at by 1 minute so the RPO timestamp never overstates snapshot coverage (#174).
        ds_started_at = (now or datetime.now(UTC)).astimezone(UTC)
        rpo_created_at = ds_started_at - RPO_BACKDATE_DELTA
        tier, retain_until = resolve_tier(cfg.retention, ds_started_at, explicit_tier=eff_tier)
        run_id = uuid.uuid4().hex[:8]
        payload_key = build_payload_key(
            ds,
            rpo_created_at,
            tier.name,
            cfg.pipeline.compression,
            prefix=eff_target_prefix,
            encryption=cfg.pipeline.encryption,
            source_host=eff_host,
            run_id=run_id,
        )
        manifest_key = manifest_key_for_payload(payload_key)

        emit_log(
            cfg.log_format,
            "INFO",
            "backup.start",
            dataset=ds,
            source_mode=cfg.source.mode,
            tier=tier.name,
            compression=cfg.pipeline.compression,
            encryption=cfg.pipeline.encryption,
            payload_key=payload_key,
            dry_run=dry_run,
        )

        if dry_run:
            zero_sha = "0" * 64
            manifest = BackupManifest(
                schema_version=MANIFEST_SCHEMA_VERSION,
                dataset=ds,
                created_at=format_utc_iso(rpo_created_at),
                tier=tier.name,
                source_mode=cfg.source.mode,
                format="n-quads",
                compression=cfg.pipeline.compression,
                compression_level=cfg.pipeline.compression_level,
                encryption=cfg.pipeline.encryption,
                plaintext_sha256=zero_sha,
                payload_sha256=zero_sha,
                plaintext_bytes=0,
                payload_bytes=0,
                quad_count=0,
                fuseki_version=fuseki_version,
                retain_until=format_utc_iso(retain_until),
                lock_mode=tier.lock_mode,
                storage_class=tier.storage_class,
                payload_key=payload_key,
                source_host=eff_host,
                started_at=format_utc_iso(ds_started_at),
                completed_at=format_utc_iso(ds_started_at),
            )
            results.append(
                BackupResult(
                    dataset=ds,
                    payload_key=payload_key,
                    manifest_key=manifest_key,
                    manifest=manifest,
                    target_type=eff_target_type,
                    dry_run=True,
                )
            )
            continue

        if cfg.source.mode == "http-stream":
            source_chunks = stream_http_nquads(cfg.source, ds, chunk_size=cfg.pipeline.chunk_size)
        elif cfg.source.mode == "admin-api":
            source_chunks = stream_admin_api_nquads(
                cfg.source,
                ds,
                chunk_size=cfg.pipeline.chunk_size,
                runtime=runtime,
                image=image,
            )
        elif cfg.source.mode == "offline-tdb2":
            source_chunks = stream_offline_tdb2_nquads(
                cfg.source,
                ds,
                chunk_size=cfg.pipeline.chunk_size,
                runtime=runtime,
                image=image,
            )
        else:
            raise BackupConfigError(f"unsupported source mode: {cfg.source.mode!r}")

        encoder = StreamingBackupEncoder(cfg.pipeline)
        payload_content_type = (
            "application/octet-stream"
            if cfg.pipeline.encryption != "none"
            else COMPRESSION_CONTENT_TYPES[cfg.pipeline.compression]
        )
        payload_meta = PutObjectMetadata(
            content_type=payload_content_type,
            tier=tier.name,
            dataset=ds,
            retain_until=retain_until,
            lock_mode=tier.lock_mode,
            storage_class=tier.storage_class,
        )
        if eff_target is None:
            raise TargetError("backup target was not initialized")
        eff_target.put_stream(payload_key, encoder.encode(source_chunks), payload_meta)
        stats = encoder.stats
        ds_completed_at = (now or datetime.now(UTC)).astimezone(UTC)
        manifest = BackupManifest(
            schema_version=MANIFEST_SCHEMA_VERSION,
            dataset=ds,
            created_at=format_utc_iso(rpo_created_at),
            tier=tier.name,
            source_mode=cfg.source.mode,
            format="n-quads",
            compression=cfg.pipeline.compression,
            compression_level=cfg.pipeline.compression_level,
            encryption=cfg.pipeline.encryption,
            plaintext_sha256=stats.plaintext_sha256,
            payload_sha256=stats.payload_sha256,
            plaintext_bytes=stats.plaintext_bytes,
            payload_bytes=stats.payload_bytes,
            quad_count=stats.quad_count,
            fuseki_version=fuseki_version,
            retain_until=format_utc_iso(retain_until),
            lock_mode=tier.lock_mode,
            storage_class=tier.storage_class,
            payload_key=payload_key,
            encryption_metadata=encoder.encryption_metadata,
            source_host=eff_host,
            started_at=format_utc_iso(ds_started_at),
            completed_at=format_utc_iso(ds_completed_at),
        )
        manifest_meta = PutObjectMetadata(
            content_type="application/json",
            tier=tier.name,
            dataset=ds,
            retain_until=retain_until,
            lock_mode=tier.lock_mode,
            storage_class=tier.storage_class,
        )
        eff_target.put_bytes(manifest_key, manifest.to_json_bytes(), manifest_meta)

        emit_log(
            cfg.log_format,
            "INFO",
            "backup.complete",
            dataset=ds,
            tier=tier.name,
            quad_count=stats.quad_count,
            plaintext_bytes=stats.plaintext_bytes,
            payload_bytes=stats.payload_bytes,
            payload_key=payload_key,
            manifest_key=manifest_key,
        )
        results.append(
            BackupResult(
                dataset=ds,
                payload_key=payload_key,
                manifest_key=manifest_key,
                manifest=manifest,
                target_type=eff_target.target_type,
                dry_run=False,
            )
        )

    return results


def list_backups(
    cfg: BackupConfig,
    *,
    target: BackupTarget | None = None,
    dataset: str | None = None,
) -> list[BackupEntry]:
    """List backups stored in the configured target (newest first)."""
    eff_target = target if target is not None else create_target(cfg.target)
    return eff_target.list_manifests(dataset=dataset)


def verify_backup(
    cfg: BackupConfig,
    *,
    target: BackupTarget | None = None,
    manifest_key: str | None = None,
    dataset: str | None = None,
) -> VerifyResult:
    """Stream-verify a backup's payload SHA-256, decompression, and plaintext SHA-256."""
    eff_target = target if target is not None else create_target(cfg.target)
    entry = _resolve_backup_entry(eff_target, manifest_key=manifest_key, dataset=dataset)
    stats = decode_and_verify_stream(
        eff_target.get_stream(entry.payload_key, chunk_size=cfg.pipeline.chunk_size),
        entry.manifest,
        sink=None,
        pipeline=cfg.pipeline,
    )
    emit_log(
        cfg.log_format,
        "INFO",
        "backup.verified",
        dataset=entry.manifest.dataset,
        manifest_key=entry.manifest_key,
        plaintext_bytes=stats.plaintext_bytes,
        payload_bytes=stats.payload_bytes,
    )
    return VerifyResult(
        manifest_key=entry.manifest_key,
        payload_key=entry.payload_key,
        manifest=entry.manifest,
        stats=stats,
    )


class _ColdRestoreExecError(RestoreError):
    """Internal error carrying whether live storage remained clean/rolled back (`safe_to_restart`)."""

    def __init__(self, message: str, *, safe_to_restart: bool) -> None:
        super().__init__(message)
        self.safe_to_restart = safe_to_restart


def _execute_cold_restore_container(
    *,
    runtime: str,
    image_ref: str,
    target_dataset: str,
    verified_nq_path: Path,
    data_mount: str,
    config_dir: Path | None,
    dry_run: bool,
) -> bool:
    stage_id = uuid.uuid4().hex[:12]
    cmd = [
        runtime,
        "run",
        "-i",
        "--rm",
        "--read-only",
        "--tmpfs",
        "/tmp:mode=1777",  # noqa: S108 - container tmpfs mountpoint
        "-v",
        data_mount,
    ]
    if config_dir is not None:
        cmd.extend(["-v", f"{config_dir.resolve()}:/fuseki/config:ro"])
    cmd.extend(
        [
            "--entrypoint",
            "sh",
            image_ref,
            "-c",
            _COLD_RESTORE_SCRIPT,
            "_",
            target_dataset,
            stage_id,
        ]
    )
    if dry_run:
        print(f"[dry-run] {format_cmd(cmd)} < {verified_nq_path}", file=sys.stderr)
        return True

    with verified_nq_path.open("rb") as fh:
        res = subprocess.run(cmd, stdin=fh, capture_output=True, check=False)
    stderr_msg = res.stderr.decode("utf-8", errors="replace").strip()
    stdout_msg = res.stdout.decode("utf-8", errors="replace").strip()
    if res.returncode != 0:
        detail = stderr_msg or stdout_msg or f"exit {res.returncode}"
        # Only restart the original container automatically when we know live storage was untouched
        # (pre-swap failure / lock conflict) or cleanly rolled back (#175).
        is_dirty = "RESTORE_SWAP_STATUS=dirty" in stderr_msg or res.returncode == 22
        is_explicit_safe = (
            "RESTORE_SWAP_STATUS=untouched" in stderr_msg
            or "RESTORE_SWAP_STATUS=rolled_back" in stderr_msg
            or res.returncode in {20, 21}
            or ("RESTORE_SWAP_STATUS=" not in stderr_msg and "attempting rollback" not in stderr_msg)
        )
        safe_to_restart = (not is_dirty) and is_explicit_safe
        raise _ColdRestoreExecError(
            f"cold restore container failed (exit {res.returncode}): {detail}",
            safe_to_restart=safe_to_restart,
        )

    for line in stdout_msg.splitlines():
        if line.strip() == "RESTORE_HAS_LUCENE=true":
            return True
        if line.strip() == "RESTORE_HAS_LUCENE=false":
            return False
    return True


def run_restore(
    cfg: BackupConfig,
    *,
    target: BackupTarget | None = None,
    manifest_key: str | None = None,
    dataset: str | None = None,
    target_dataset: str | None = None,
    mode: RestoreMode = "cold",
    allow_stale_lucene: bool = False,
    data_volume: str | None = None,
    data_dir: Path | None = None,
    config_dir: Path | None = None,
    container_name: str | None = None,
    image: str | None = None,
    live_username: str | None = None,
    live_password_ref: SecretRef | None = None,
    runtime: str | None = None,
    dry_run: bool = False,
) -> RestoreResult:
    """Verify and restore a dataset backup using atomic `--mode cold` or opt-in `--mode live`."""
    if mode not in {"cold", "live"}:
        raise RestoreError(f"invalid restore mode {mode!r} (expected 'cold' or 'live')")

    eff_target = target if target is not None else create_target(cfg.target)
    entry = _resolve_backup_entry(eff_target, manifest_key=manifest_key, dataset=dataset)
    eff_target_dataset = validate_dataset_name(target_dataset or entry.manifest.dataset)

    if mode == "live" and not allow_stale_lucene:
        raise RestoreError(
            "live restore via PUT /{dataset}/data does NOT purge or deduplicate Jena's embedded Lucene "
            "fulltext index (stale deleted triples and duplicate search hits will occur). "
            "Use `--mode cold` (recommended) for atomic TDB2 + Lucene recovery, or pass "
            "`--allow-stale-lucene` explicitly if targeting a non-Lucene dataset or if you will run "
            "`jena.textindexer` offline immediately afterward."
        )

    emit_log(
        cfg.log_format,
        "INFO",
        "restore.start",
        mode=mode,
        manifest_key=entry.manifest_key,
        source_dataset=entry.manifest.dataset,
        target_dataset=eff_target_dataset,
        dry_run=dry_run,
    )

    # Always verify dual SHA-256 and decompress into a private 0700/0600 staging file BEFORE touching live data.
    with tempfile.TemporaryDirectory(prefix="pgfuseki-restore-") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        verified_nq = Path(tmp_dir) / f"{eff_target_dataset}.nq"
        fd = os.open(str(verified_nq), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as sink:
            stats = decode_and_verify_stream(
                eff_target.get_stream(entry.payload_key, chunk_size=cfg.pipeline.chunk_size),
                entry.manifest,
                sink=sink,
                pipeline=cfg.pipeline,
            )

        if mode == "live":
            if dry_run:
                emit_log(
                    cfg.log_format,
                    "INFO",
                    "restore.dry_run",
                    mode="live",
                    url=f"{cfg.source.url}/{eff_target_dataset}/data",
                    plaintext_bytes=stats.plaintext_bytes,
                )
            else:
                put_live_nquads(
                    cfg.source,
                    eff_target_dataset,
                    verified_nq,
                    username=live_username,
                    password_ref=live_password_ref,
                )
            emit_log(
                cfg.log_format,
                "WARNING",
                "restore.live_complete",
                dataset=eff_target_dataset,
                plaintext_bytes=stats.plaintext_bytes,
                note="run offline jena.textindexer if this dataset uses Lucene fulltext search",
            )
            return RestoreResult(
                mode="live",
                manifest_key=entry.manifest_key,
                payload_key=entry.payload_key,
                source_dataset=entry.manifest.dataset,
                target_dataset=eff_target_dataset,
                stats=stats,
                lucene_rebuilt=False,
                dry_run=dry_run,
            )

        # Cold restore: tdb2.tdbloader -> jena.textindexer -> atomic swap inside /fuseki/data.
        eff_volume = data_volume if data_volume is not None else cfg.source.data_volume
        eff_data_dir = data_dir if data_dir is not None else cfg.source.data_dir
        if eff_volume and eff_data_dir is not None:
            raise RestoreError("cold restore accepts either data_volume or data_dir, not both")
        if eff_volume:
            data_mount = f"{eff_volume}:/fuseki/data"
        elif eff_data_dir is not None:
            data_mount = f"{eff_data_dir.resolve()}:/fuseki/data"
        else:
            raise RestoreError(
                "cold restore requires a target storage volume or host data directory "
                "(pass --volume / --data-dir or configure source.data_volume / source.data_dir)"
            )

        eff_image = image or cfg.source.image
        if not eff_image:
            raise RestoreError("cold restore requires a pgfuseki container image (pass --image or set source.image)")
        eff_config_dir = config_dir if config_dir is not None else cfg.source.config_dir
        rt = detect_runtime(runtime)

        # Exclusivity guard (#176): reject active containers mounting the target volume/dir.
        if not dry_run:
            active_others = containers_using_mount(
                volume_name=eff_volume,
                host_dir=eff_data_dir,
                exclude_container=container_name,
                runtime=rt,
            )
            if active_others:
                joined = ", ".join(active_others)
                hint = (
                    "stop those containers before running cold restore"
                    if container_name
                    else "pass --container <name> or stop those containers before running cold restore"
                )
                raise RestoreError(f"target data store is currently mounted by running container(s): {joined}; {hint}")

        was_running = False
        if container_name and not dry_run:
            was_running = container_running(container_name, runtime=rt)
            if was_running:
                emit_log(cfg.log_format, "INFO", "restore.stopping_container", container=container_name)
                run_cmd([rt, "stop", container_name], capture=True)

        restore_succeeded = False
        safe_to_restart = True
        try:
            lucene_rebuilt = _execute_cold_restore_container(
                runtime=rt,
                image_ref=eff_image,
                target_dataset=eff_target_dataset,
                verified_nq_path=verified_nq,
                data_mount=data_mount,
                config_dir=eff_config_dir,
                dry_run=dry_run,
            )
            restore_succeeded = True
        except _ColdRestoreExecError as exc:
            safe_to_restart = exc.safe_to_restart
            raise
        except Exception:
            safe_to_restart = False
            raise
        finally:
            if container_name and was_running and not dry_run:
                if safe_to_restart:
                    emit_log(cfg.log_format, "INFO", "restore.starting_container", container=container_name)
                    run_cmd([rt, "start", container_name], capture=True)
                    if restore_succeeded:
                        ready, detail = wait_for_container_ready(container_name, runtime=rt, timeout=45.0)
                        if not ready:
                            emit_log(
                                cfg.log_format,
                                "ERROR",
                                "restore.readiness_failed",
                                container=container_name,
                                detail=detail,
                            )
                            raise RestoreError(
                                f"cold restore data swap succeeded, but restarted container {container_name!r} "
                                f"failed readiness verification: {detail}"
                            )
                else:
                    emit_log(
                        cfg.log_format,
                        "ERROR",
                        "restore.restart_skipped_dirty_state",
                        container=container_name,
                        note="inspect /fuseki/data/.restore-prev-* before manually restarting Fuseki",
                    )

        emit_log(
            cfg.log_format,
            "INFO",
            "restore.cold_complete",
            source_dataset=entry.manifest.dataset,
            target_dataset=eff_target_dataset,
            plaintext_bytes=stats.plaintext_bytes,
            lucene_rebuilt=lucene_rebuilt,
            dry_run=dry_run,
        )
        return RestoreResult(
            mode="cold",
            manifest_key=entry.manifest_key,
            payload_key=entry.payload_key,
            source_dataset=entry.manifest.dataset,
            target_dataset=eff_target_dataset,
            stats=stats,
            lucene_rebuilt=lucene_rebuilt,
            dry_run=dry_run,
        )
