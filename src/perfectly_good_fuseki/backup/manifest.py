"""Versioned JSON backup manifests (`schema_version: 1`) and safe object key helpers."""

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from perfectly_good_fuseki.backup.config import (
    VALID_COMPRESSIONS,
    VALID_ENCRYPTIONS,
    VALID_LOCK_MODES,
    VALID_SOURCE_MODES,
    CompressionKind,
    EncryptionKind,
    LockMode,
    SourceMode,
    validate_dataset_name,
    validate_prefix,
)

MANIFEST_SCHEMA_VERSION = 1
MANIFEST_SUFFIX = ".manifest.json"
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_KEY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

COMPRESSION_EXTENSIONS: dict[CompressionKind, str] = {
    "zstd": ".nq.zst",
    "gzip": ".nq.gz",
    "none": ".nq",
}

COMPRESSION_CONTENT_TYPES: dict[CompressionKind, str] = {
    "zstd": "application/zstd",
    "gzip": "application/gzip",
    "none": "application/n-quads",
}


class ManifestError(ValueError):
    """Raised when a backup manifest is malformed or unsupported."""


def sanitize_object_key(key: str) -> str:
    """Validate an object key has no traversal segments, leading slashes, or control characters."""
    cleaned = key.strip()
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned:
        raise ManifestError(f"unsafe object key: {key!r}")
    parts = cleaned.split("/")
    for part in parts:
        if not part or part in {".", ".."} or not SAFE_KEY_SEGMENT_RE.fullmatch(part):
            raise ManifestError(f"unsafe segment {part!r} in object key {key!r}")
    return "/".join(parts)


def build_payload_key(
    dataset: str,
    created_at: datetime,
    tier: str,
    compression: CompressionKind,
    *,
    prefix: str = "",
    encryption: EncryptionKind = "none",
    source_host: str | None = None,
    run_id: str | None = None,
) -> str:
    """Construct a date-partitioned object key for a dataset backup (optionally suffixed with `run_id`)."""
    ds = validate_dataset_name(dataset)
    utc_dt = created_at.astimezone(UTC)
    stamp = utc_dt.strftime("%Y%m%dT%H%M%SZ")
    ext = COMPRESSION_EXTENSIONS[compression]
    if encryption != "none":
        ext = f"{ext}.enc"
    host_part = f"_{source_host}" if source_host else ""
    run_part = ""
    if run_id is not None:
        cleaned_run_id = run_id.strip()
        if not cleaned_run_id or not SAFE_KEY_SEGMENT_RE.fullmatch(cleaned_run_id):
            raise ManifestError(f"unsafe run_id: {run_id!r}")
        run_part = f"_{cleaned_run_id}"
    rel = f"{ds}/{utc_dt:%Y}/{utc_dt:%m}/{utc_dt:%d}/{ds}{host_part}_{stamp}_{tier}{run_part}{ext}"
    clean_prefix = validate_prefix(prefix)
    full = f"{clean_prefix}/{rel}" if clean_prefix else rel
    return sanitize_object_key(full)


def manifest_key_for_payload(payload_key: str) -> str:
    """Return the companion `.manifest.json` key for a payload key."""
    return sanitize_object_key(f"{sanitize_object_key(payload_key)}{MANIFEST_SUFFIX}")


def format_utc_iso(dt: datetime) -> str:
    """Format a timezone-aware datetime as canonical RFC 3339 UTC (`YYYY-MM-DDTHH:MM:SSZ`)."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(raw: str) -> datetime:
    """Parse an RFC 3339 / ISO-8601 timestamp string into a UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ManifestError(f"invalid ISO-8601 timestamp: {raw!r}") from exc
    if dt.tzinfo is None:
        raise ManifestError(f"timestamp must be timezone-aware: {raw!r}")
    return dt.astimezone(UTC)


@dataclass(frozen=True)
class BackupManifest:
    """Immutable metadata and integrity record stored alongside every backup payload."""

    schema_version: int
    dataset: str
    created_at: str
    tier: str
    source_mode: SourceMode
    format: str
    compression: CompressionKind
    compression_level: int
    encryption: EncryptionKind
    plaintext_sha256: str
    payload_sha256: str
    plaintext_bytes: int
    payload_bytes: int
    quad_count: int
    fuseki_version: str
    retain_until: str
    lock_mode: LockMode = "NONE"
    storage_class: str = "STANDARD"
    payload_key: str = ""
    encryption_metadata: dict[str, Any] = field(default_factory=dict)
    source_host: str = ""
    started_at: str = ""
    completed_at: str = ""

    def __post_init__(self) -> None:
        if self.schema_version != MANIFEST_SCHEMA_VERSION:
            raise ManifestError(
                f"unsupported manifest schema_version={self.schema_version!r} (expected {MANIFEST_SCHEMA_VERSION})"
            )
        validate_dataset_name(self.dataset)
        parse_utc_iso(self.created_at)
        parse_utc_iso(self.retain_until)
        if self.source_mode not in VALID_SOURCE_MODES:
            raise ManifestError(f"invalid source_mode in manifest: {self.source_mode!r}")
        if self.format != "n-quads":
            raise ManifestError(f"unsupported backup format in manifest: {self.format!r}")
        if self.compression not in VALID_COMPRESSIONS:
            raise ManifestError(f"invalid compression in manifest: {self.compression!r}")
        if self.encryption not in VALID_ENCRYPTIONS:
            raise ManifestError(f"unsupported encryption in manifest: {self.encryption!r}")
        if not SHA256_HEX_RE.fullmatch(self.plaintext_sha256):
            raise ManifestError(f"invalid plaintext_sha256 in manifest: {self.plaintext_sha256!r}")
        if not SHA256_HEX_RE.fullmatch(self.payload_sha256):
            raise ManifestError(f"invalid payload_sha256 in manifest: {self.payload_sha256!r}")
        if self.plaintext_bytes < 0 or self.payload_bytes < 0 or self.quad_count < 0:
            raise ManifestError("byte counts and quad_count in manifest must be non-negative")
        if self.lock_mode not in VALID_LOCK_MODES:
            raise ManifestError(f"invalid lock_mode in manifest: {self.lock_mode!r}")
        if self.payload_key:
            sanitize_object_key(self.payload_key)

    @property
    def created_at_dt(self) -> datetime:
        return parse_utc_iso(self.created_at)

    @property
    def retain_until_dt(self) -> datetime:
        return parse_utc_iso(self.retain_until)

    def as_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "schema_version": self.schema_version,
            "dataset": self.dataset,
            "created_at": self.created_at,
            "tier": self.tier,
            "source_mode": self.source_mode,
            "format": self.format,
            "compression": self.compression,
            "compression_level": self.compression_level,
            "encryption": self.encryption,
            "plaintext_sha256": self.plaintext_sha256,
            "payload_sha256": self.payload_sha256,
            "plaintext_bytes": self.plaintext_bytes,
            "payload_bytes": self.payload_bytes,
            "quad_count": self.quad_count,
            "fuseki_version": self.fuseki_version,
            "retain_until": self.retain_until,
            "lock_mode": self.lock_mode,
            "storage_class": self.storage_class,
            "payload_key": self.payload_key,
        }
        if self.encryption_metadata:
            doc["encryption_metadata"] = dict(self.encryption_metadata)
        if self.source_host:
            doc["source_host"] = self.source_host
        if self.started_at:
            doc["started_at"] = self.started_at
        if self.completed_at:
            doc["completed_at"] = self.completed_at
        return doc

    def to_json_bytes(self) -> bytes:
        return (json.dumps(self.as_dict(), indent=2, sort_keys=False) + "\n").encode("utf-8")

    @classmethod
    def from_json_bytes(cls, data: bytes, *, fallback_payload_key: str = "") -> BackupManifest:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ManifestError(f"invalid JSON in backup manifest: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ManifestError("backup manifest JSON root must be an object")

        if "schema_version" not in parsed:
            raise ManifestError("backup manifest missing required field(s): schema_version")
        raw_schema_ver = parsed["schema_version"]
        if isinstance(raw_schema_ver, bool) or not isinstance(raw_schema_ver, int):
            raise ManifestError(f"invalid manifest schema_version: {raw_schema_ver!r}")
        if raw_schema_ver != MANIFEST_SCHEMA_VERSION:
            raise ManifestError(
                f"unsupported manifest schema_version={raw_schema_ver!r} (expected {MANIFEST_SCHEMA_VERSION})"
            )

        required = {
            "schema_version",
            "dataset",
            "created_at",
            "tier",
            "source_mode",
            "format",
            "compression",
            "compression_level",
            "encryption",
            "plaintext_sha256",
            "payload_sha256",
            "plaintext_bytes",
            "payload_bytes",
            "quad_count",
            "fuseki_version",
            "retain_until",
        }
        missing = sorted(required - set(parsed))
        if missing:
            raise ManifestError(f"backup manifest missing required field(s): {', '.join(missing)}")

        raw_source = str(parsed["source_mode"])
        if raw_source == "http-stream":
            source_mode: SourceMode = "http-stream"
        elif raw_source == "admin-api":
            source_mode = "admin-api"
        elif raw_source == "offline-tdb2":
            source_mode = "offline-tdb2"
        else:
            raise ManifestError(f"invalid source_mode in manifest: {raw_source!r}")

        raw_comp = str(parsed["compression"])
        if raw_comp == "zstd":
            compression: CompressionKind = "zstd"
        elif raw_comp == "gzip":
            compression = "gzip"
        elif raw_comp == "none":
            compression = "none"
        else:
            raise ManifestError(f"invalid compression in manifest: {raw_comp!r}")

        raw_enc = str(parsed["encryption"])
        if raw_enc == "none":
            encryption: EncryptionKind = "none"
        elif raw_enc == "x25519":
            encryption = "x25519"
        elif raw_enc == "aws-kms":
            encryption = "aws-kms"
        else:
            raise ManifestError(f"unsupported encryption in manifest: {raw_enc!r}")

        raw_enc_meta = parsed.get("encryption_metadata")
        if raw_enc_meta is None:
            enc_meta: dict[str, Any] = {}
        elif isinstance(raw_enc_meta, dict):
            enc_meta = dict(raw_enc_meta)
        else:
            raise ManifestError("invalid encryption_metadata in manifest: must be a JSON object")

        raw_lock = str(parsed.get("lock_mode", "NONE")).upper()
        if raw_lock == "NONE":
            lock_mode: LockMode = "NONE"
        elif raw_lock == "GOVERNANCE":
            lock_mode = "GOVERNANCE"
        elif raw_lock == "COMPLIANCE":
            lock_mode = "COMPLIANCE"
        else:
            raise ManifestError(f"invalid lock_mode in manifest: {raw_lock!r}")

        payload_key = str(parsed.get("payload_key") or fallback_payload_key)
        return cls(
            schema_version=int(parsed["schema_version"]),
            dataset=str(parsed["dataset"]),
            created_at=str(parsed["created_at"]),
            tier=str(parsed["tier"]),
            source_mode=source_mode,
            format=str(parsed["format"]),
            compression=compression,
            compression_level=int(parsed["compression_level"]),
            encryption=encryption,
            plaintext_sha256=str(parsed["plaintext_sha256"]).lower(),
            payload_sha256=str(parsed["payload_sha256"]).lower(),
            plaintext_bytes=int(parsed["plaintext_bytes"]),
            payload_bytes=int(parsed["payload_bytes"]),
            quad_count=int(parsed["quad_count"]),
            fuseki_version=str(parsed["fuseki_version"]),
            retain_until=str(parsed["retain_until"]),
            lock_mode=lock_mode,
            storage_class=str(parsed.get("storage_class", "STANDARD")).upper(),
            payload_key=payload_key,
            encryption_metadata=enc_meta,
            source_host=str(parsed.get("source_host") or ""),
            started_at=str(parsed.get("started_at") or ""),
            completed_at=str(parsed.get("completed_at") or ""),
        )
