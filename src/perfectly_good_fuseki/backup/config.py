"""Strict fail-closed configuration schema, secret references, and GFS retention tiers."""

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from perfectly_good_fuseki.common import suggest_match

DATASET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
TIER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
STORAGE_CLASS_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]*$")
S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
S3_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
AZURE_CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])?$")
AZURE_ACCOUNT_RE = re.compile(r"^[a-z0-9]{3,24}$")

VALID_SOURCE_MODES = ("http-stream", "admin-api", "offline-tdb2")
VALID_COMPRESSIONS = ("zstd", "gzip", "none")
VALID_ENCRYPTIONS = ("none", "x25519", "aws-kms")
VALID_LOCK_MODES = ("NONE", "GOVERNANCE", "COMPLIANCE")
VALID_TARGET_TYPES = ("filesystem", "s3", "azure-blob")
VALID_S3_ADDRESSING_STYLES = ("auto", "path", "virtual")
VALID_S3_SSE = ("AES256", "aws:kms")
VALID_AZURE_ACCESS_TIERS = ("Hot", "Cool", "Cold", "Archive")
VALID_LOG_FORMATS = ("text", "json")

WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}

type SourceMode = Literal["http-stream", "admin-api", "offline-tdb2"]
type CompressionKind = Literal["zstd", "gzip", "none"]
type EncryptionKind = Literal["none", "x25519", "aws-kms"]
type LockMode = Literal["NONE", "GOVERNANCE", "COMPLIANCE"]
type TargetType = Literal["filesystem", "s3", "azure-blob"]
type S3AddressingStyle = Literal["auto", "path", "virtual"]
type S3SseMode = Literal["AES256", "aws:kms"]
type AzureAccessTier = Literal["Hot", "Cool", "Cold", "Archive"]
type LogFormat = Literal["text", "json"]


class BackupConfigError(ValueError):
    """Raised when backup/restore configuration is invalid or incomplete."""


class SecretValue:
    """Wrapper around a resolved secret string that never leaks in `repr`/`str`."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise BackupConfigError("resolved secret value must not be empty")
        self._value = value

    def get_secret_value(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "SecretValue('***')"

    def __str__(self) -> str:
        return "***"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretValue):
            return self._value == other._value
        return NotImplemented


@dataclass(frozen=True)
class SecretRef:
    """Reference to a secret via `env://VAR`, `file:///path`, or direct env-injected value."""

    scheme: Literal["env", "file", "direct"]
    target: str

    @classmethod
    def parse(cls, raw: str, *, allow_direct: bool = False, field_name: str = "secret") -> SecretRef:
        text = raw.strip()
        if not text:
            raise BackupConfigError(f"{field_name} must not be empty")
        if text.startswith("env://"):
            var_name = text[6:].strip()
            if not var_name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var_name):
                raise BackupConfigError(f"invalid env:// secret reference for {field_name}: {raw!r}")
            return cls(scheme="env", target=var_name)
        if text.startswith("file://"):
            file_path = text[7:].strip()
            if not file_path:
                raise BackupConfigError(f"invalid file:// secret reference for {field_name}: {raw!r}")
            return cls(scheme="file", target=file_path)
        if allow_direct:
            return cls(scheme="direct", target=text)
        raise BackupConfigError(
            f"{field_name} in config files must use an 'env://VAR' or 'file:///path' secret reference "
            "(plaintext secrets in config files are rejected)"
        )

    def resolve(self, env: Mapping[str, str] | None = None) -> SecretValue:
        source_env = os.environ if env is None else env
        if self.scheme == "direct":
            return SecretValue(self.target)
        if self.scheme == "env":
            val = source_env.get(self.target)
            if val is None or not val:
                raise BackupConfigError(f"secret environment variable {self.target!r} is not set or empty")
            return SecretValue(val)
        if self.scheme == "file":
            path = Path(self.target)
            if not path.is_file():
                raise BackupConfigError(f"secret file does not exist: {path}")
            val = path.read_text(encoding="utf-8").rstrip("\r\n")
            if not val:
                raise BackupConfigError(f"secret file is empty: {path}")
            return SecretValue(val)
        raise BackupConfigError(f"unsupported secret scheme: {self.scheme!r}")

    def describe(self) -> str:
        if self.scheme == "direct":
            return "<env-injected>"
        return f"{self.scheme}://{self.target}"


def validate_dataset_name(name: str) -> str:
    cleaned = name.strip().lstrip("/")
    if not cleaned or not DATASET_NAME_RE.fullmatch(cleaned):
        raise BackupConfigError(
            f"invalid dataset name {name!r}: must match {DATASET_NAME_RE.pattern} (no slashes or traversal)"
        )
    return cleaned


def validate_prefix(prefix: str) -> str:
    cleaned = prefix.strip().strip("/")
    if not cleaned:
        return ""
    parts = cleaned.split("/")
    for part in parts:
        if not part or part in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            raise BackupConfigError(f"invalid target prefix {prefix!r}: unsafe path segment {part!r}")
    return "/".join(parts)


def sanitize_source_host(raw: str) -> str:
    """Sanitize a host/instance identifier for safe inclusion in backup filenames and manifests."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip(".-")
    if not cleaned or cleaned in {".", ".."}:
        raise BackupConfigError(f"invalid source.host {raw!r}: must contain alphanumeric characters")
    return cleaned[:63]


def _reject_unknown_keys(mapping: Mapping[str, Any], allowed: set[str], section: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        details = ", ".join(f"{k!r}{suggest_match(k, allowed)}" for k in unknown)
        raise BackupConfigError(f"unknown key(s) in '{section}': {details}")


def _expect_mapping(raw: Any, section: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise BackupConfigError(f"'{section}' must be a mapping/table")
    return raw


def _expect_bool(raw: Any, field_name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise BackupConfigError(f"'{field_name}' must be a boolean")


def _expect_int(raw: Any, field_name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise BackupConfigError(f"'{field_name}' must be an integer")
    if minimum is not None and raw < minimum:
        raise BackupConfigError(f"'{field_name}' must be >= {minimum} (got {raw})")
    if maximum is not None and raw > maximum:
        raise BackupConfigError(f"'{field_name}' must be <= {maximum} (got {raw})")
    return raw


def _expect_float(raw: Any, field_name: str, *, minimum: float | None = None) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise BackupConfigError(f"'{field_name}' must be a number")
    val = float(raw)
    if minimum is not None and val < minimum:
        raise BackupConfigError(f"'{field_name}' must be >= {minimum} (got {val})")
    return val


def _parse_bool_env(raw: str, name: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise BackupConfigError(f"invalid boolean for {name}: {raw!r}")


def _parse_int_env(raw: str, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise BackupConfigError(f"invalid integer for {name}: {raw!r}") from exc
    return _expect_int(val, name, minimum=minimum, maximum=maximum)


def _validate_match_rule(rule: str) -> str:
    cleaned = rule.strip()
    if not cleaned:
        raise BackupConfigError("retention tier 'match' must not be empty")
    if cleaned.lower() == "always":
        return "always"

    clauses = [part.strip() for part in cleaned.split(",") if part.strip()]
    if not clauses:
        raise BackupConfigError(f"invalid retention tier match rule: {rule!r}")
    for clause in clauses:
        if "=" not in clause:
            raise BackupConfigError(
                f"invalid match clause {clause!r}: expected 'always' or key=value "
                "(keys: weekday, day_of_month, month, month_day)"
            )
        key, raw_vals = (s.strip().lower() for s in clause.split("=", 1))
        alternatives = [v.strip().lower() for v in raw_vals.split("|") if v.strip()]
        if not alternatives:
            raise BackupConfigError(f"empty value in match clause {clause!r}")
        if key == "weekday":
            for alt in alternatives:
                if alt not in WEEKDAY_MAP:
                    raise BackupConfigError(
                        f"invalid weekday {alt!r} in {clause!r} (expected mon..sun or monday..sunday)"
                    )
        elif key == "day_of_month":
            for alt in alternatives:
                if not alt.isdigit() or not (1 <= int(alt) <= 31):
                    raise BackupConfigError(f"invalid day_of_month {alt!r} in {clause!r} (expected 1..31)")
        elif key == "month":
            for alt in alternatives:
                if not alt.isdigit() or not (1 <= int(alt) <= 12):
                    raise BackupConfigError(f"invalid month {alt!r} in {clause!r} (expected 1..12)")
        elif key == "month_day":
            for alt in alternatives:
                if not re.fullmatch(r"\d{2}-\d{2}", alt):
                    raise BackupConfigError(f"invalid month_day {alt!r} in {clause!r} (expected MM-DD, e.g. 01-01)")
                mm, dd = int(alt[:2]), int(alt[3:])
                if not (1 <= mm <= 12 and 1 <= dd <= 31):
                    raise BackupConfigError(f"out-of-range month_day {alt!r} in {clause!r}")
        else:
            raise BackupConfigError(
                f"unknown match key {key!r} in {clause!r} (allowed: weekday, day_of_month, month, month_day)"
            )
    return cleaned


def matches_tier_rule(rule: str, local_dt: datetime) -> bool:
    """Evaluate a validated retention tier calendar rule against a timezone-aware local datetime."""
    if rule.strip().lower() == "always":
        return True
    for clause in (part.strip() for part in rule.split(",") if part.strip()):
        key, raw_vals = (s.strip().lower() for s in clause.split("=", 1))
        alternatives = [v.strip().lower() for v in raw_vals.split("|") if v.strip()]
        if key == "weekday":
            if local_dt.weekday() not in {WEEKDAY_MAP[a] for a in alternatives}:
                return False
        elif key == "day_of_month":
            if local_dt.day not in {int(a) for a in alternatives}:
                return False
        elif key == "month":
            if local_dt.month not in {int(a) for a in alternatives}:
                return False
        elif key == "month_day":
            today = f"{local_dt.month:02d}-{local_dt.day:02d}"
            if today not in alternatives:
                return False
        else:
            raise BackupConfigError(f"unknown match key {key!r}")
    return True


@dataclass(frozen=True)
class RetentionTier:
    """Single GFS retention tier definition driving tagging, Object Lock, lifecycle, and pruning."""

    name: str
    match: str
    retain_days: int
    keep_count: int | None = None
    lock_mode: LockMode = "NONE"
    storage_class: str = "STANDARD"

    def __post_init__(self) -> None:
        if not TIER_NAME_RE.fullmatch(self.name):
            raise BackupConfigError(f"invalid retention tier name {self.name!r}: must match {TIER_NAME_RE.pattern}")
        _validate_match_rule(self.match)
        _expect_int(self.retain_days, f"retention.tiers.{self.name}.retain_days", minimum=1)
        if self.keep_count is not None:
            _expect_int(self.keep_count, f"retention.tiers.{self.name}.keep_count", minimum=1)
        if self.lock_mode not in VALID_LOCK_MODES:
            raise BackupConfigError(
                f"invalid lock_mode {self.lock_mode!r} for tier {self.name!r} (expected one of {VALID_LOCK_MODES})"
            )
        if not STORAGE_CLASS_RE.fullmatch(self.storage_class):
            raise BackupConfigError(
                f"invalid storage_class {self.storage_class!r} for tier {self.name!r} "
                f"(must match {STORAGE_CLASS_RE.pattern})"
            )


def default_retention_tiers() -> tuple[RetentionTier, ...]:
    """Default 4-tier Grandfather-Father-Son (GFS) retention schedule."""
    return (
        RetentionTier(name="yearly", match="month_day=01-01", retain_days=365, keep_count=3),
        RetentionTier(name="monthly", match="day_of_month=1", retain_days=90, keep_count=6),
        RetentionTier(name="weekly", match="weekday=sun", retain_days=28, keep_count=4),
        RetentionTier(name="daily", match="always", retain_days=7, keep_count=7),
    )


@dataclass(frozen=True)
class RetentionConfig:
    """Unified retention configuration shared by backup classification, WORM locks, and pruning."""

    timezone: str = "UTC"
    min_keep_per_dataset: int = 1
    tiers: tuple[RetentionTier, ...] = field(default_factory=default_retention_tiers)
    default_tier: str | None = None

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise BackupConfigError(f"invalid retention.timezone: {self.timezone!r}") from exc
        _expect_int(self.min_keep_per_dataset, "retention.min_keep_per_dataset", minimum=1)
        if not self.tiers:
            raise BackupConfigError("retention.tiers must contain at least one tier")
        seen: set[str] = set()
        for tier in self.tiers:
            if tier.name in seen:
                raise BackupConfigError(f"duplicate retention tier name: {tier.name!r}")
            seen.add(tier.name)
        if self.default_tier is not None and self.default_tier not in seen:
            raise BackupConfigError(
                f"unknown retention tier {self.default_tier!r}{suggest_match(self.default_tier, seen)} "
                f"(configured tiers: {', '.join(sorted(seen))})"
            )


def resolve_tier(
    retention: RetentionConfig,
    now_utc: datetime,
    *,
    explicit_tier: str | None = None,
) -> tuple[RetentionTier, datetime]:
    """Resolve the active `RetentionTier` and UTC `retain_until` timestamp."""
    if now_utc.tzinfo is None:
        raise BackupConfigError("now_utc must be timezone-aware")

    if explicit_tier is not None:
        tier_map = {t.name: t for t in retention.tiers}
        chosen = tier_map.get(explicit_tier)
        if chosen is None:
            raise BackupConfigError(
                f"unknown retention tier {explicit_tier!r}{suggest_match(explicit_tier, tier_map)} "
                f"(configured tiers: {', '.join(tier_map)})"
            )
    else:
        local_dt = now_utc.astimezone(ZoneInfo(retention.timezone))
        chosen = None
        for tier in retention.tiers:
            if matches_tier_rule(tier.match, local_dt):
                chosen = tier
                break
        if chosen is None:
            raise BackupConfigError(
                f"no retention tier matched {local_dt.isoformat()} in timezone {retention.timezone!r} "
                "(add a fallback tier with match='always' or pass --tier)"
            )

    retain_until = now_utc + timedelta(days=chosen.retain_days)
    return chosen, retain_until


@dataclass(frozen=True)
class FusekiSourceConfig:
    """Source connection and dataset selection configuration."""

    mode: SourceMode = "http-stream"
    url: str = "http://127.0.0.1:3030"
    datasets: tuple[str, ...] = ("default",)
    all_datasets: bool = False
    username: str = "backup_user"
    password: SecretRef | None = None
    admin_username: str = "admin"
    admin_password: SecretRef | None = None
    timeout_seconds: float = 300.0
    verify_tls: bool = True
    ca_bundle: Path | None = None
    data_volume: str | None = None
    data_dir: Path | None = None
    backup_dir_in_container: str = "/fuseki/data/backups"
    image: str | None = None
    config_dir: Path | None = None
    source_host: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in VALID_SOURCE_MODES:
            raise BackupConfigError(
                f"invalid source.mode {self.mode!r}{suggest_match(self.mode, VALID_SOURCE_MODES)} "
                f"(expected one of {VALID_SOURCE_MODES})"
            )
        if not (self.url.startswith("http://") or self.url.startswith("https://")):
            raise BackupConfigError(f"invalid source.url {self.url!r}: must start with http:// or https://")
        if not self.all_datasets and not self.datasets:
            raise BackupConfigError("source.datasets must not be empty unless source.all_datasets is true")
        for ds in self.datasets:
            validate_dataset_name(ds)
        _expect_float(self.timeout_seconds, "source.timeout_seconds", minimum=1.0)
        if self.data_volume and self.data_dir:
            raise BackupConfigError("source.data_volume and source.data_dir are mutually exclusive")
        if self.source_host is not None:
            sanitize_source_host(self.source_host)


@dataclass(frozen=True)
class PipelineConfig:
    """Streaming compression, client-side AEAD encryption, and chunking settings."""

    compression: CompressionKind = "zstd"
    compression_level: int = 6
    encryption: EncryptionKind = "none"
    chunk_size: int = 65536
    x25519_public_key: str | None = None
    x25519_private_key: SecretRef | None = None
    kms_key_id: str | None = None
    kms_region: str = "us-east-1"
    kms_endpoint_url: str | None = None
    kms_access_key_id: SecretRef | None = None
    kms_secret_access_key: SecretRef | None = None

    def __post_init__(self) -> None:
        if self.compression not in VALID_COMPRESSIONS:
            raise BackupConfigError(
                f"invalid pipeline.compression {self.compression!r} (expected one of {VALID_COMPRESSIONS})"
            )
        if self.compression == "zstd":
            _expect_int(self.compression_level, "pipeline.compression_level", minimum=1, maximum=19)
        elif self.compression == "gzip":
            _expect_int(self.compression_level, "pipeline.compression_level", minimum=1, maximum=9)
        if self.encryption not in VALID_ENCRYPTIONS:
            raise BackupConfigError(
                f"invalid pipeline.encryption {self.encryption!r} (expected one of {VALID_ENCRYPTIONS})"
            )
        _expect_int(self.chunk_size, "pipeline.chunk_size", minimum=4096)
        if self.kms_endpoint_url is not None and not (
            self.kms_endpoint_url.startswith("http://") or self.kms_endpoint_url.startswith("https://")
        ):
            raise BackupConfigError(
                f"invalid pipeline.kms_endpoint_url {self.kms_endpoint_url!r}: must start with http:// or https://"
            )
        if (self.kms_access_key_id is None) != (self.kms_secret_access_key is None):
            raise BackupConfigError(
                "pipeline.kms_access_key_id and pipeline.kms_secret_access_key must be set together"
            )


@dataclass(frozen=True)
class FilesystemTargetConfig:
    """Atomic local/mounted filesystem backup target configuration."""

    type: Literal["filesystem"] = "filesystem"
    path: Path = Path("./backups")
    prefix: str = ""

    def __post_init__(self) -> None:
        if self.type != "filesystem":
            raise BackupConfigError(f"invalid filesystem target type: {self.type!r}")
        validate_prefix(self.prefix)


@dataclass(frozen=True)
class S3TargetConfig:
    """Write-only-safe AWS S3 (and S3-compatible) backup target configuration."""

    bucket: str
    type: Literal["s3"] = "s3"
    region: str = "us-east-1"
    prefix: str = ""
    endpoint_url: str | None = None
    addressing_style: S3AddressingStyle = "auto"
    sse: S3SseMode | None = None
    kms_key_id: str | None = None
    access_key_id: SecretRef | None = None
    secret_access_key: SecretRef | None = None
    session_token: SecretRef | None = None
    multipart_chunk_size_mb: int = 8
    verify_tls: bool = True
    ca_bundle: Path | None = None

    def __post_init__(self) -> None:
        if self.type != "s3":
            raise BackupConfigError(f"invalid s3 target type: {self.type!r}")
        if not self.bucket or ".." in self.bucket or not S3_BUCKET_RE.fullmatch(self.bucket):
            raise BackupConfigError(
                f"invalid target.bucket {self.bucket!r}: must be 3-63 lowercase letters, digits, '.', or '-' "
                "without consecutive dots"
            )
        if not self.region or not S3_REGION_RE.fullmatch(self.region):
            raise BackupConfigError(f"invalid target.region {self.region!r}: must match {S3_REGION_RE.pattern}")
        validate_prefix(self.prefix)
        if self.endpoint_url is not None and not (
            self.endpoint_url.startswith("http://") or self.endpoint_url.startswith("https://")
        ):
            raise BackupConfigError(
                f"invalid target.endpoint_url {self.endpoint_url!r}: must start with http:// or https://"
            )
        if self.addressing_style not in VALID_S3_ADDRESSING_STYLES:
            raise BackupConfigError(
                f"invalid target.addressing_style {self.addressing_style!r} "
                f"(expected one of {VALID_S3_ADDRESSING_STYLES})"
            )
        if self.sse is not None and self.sse not in VALID_S3_SSE:
            raise BackupConfigError(f"invalid target.sse {self.sse!r} (expected one of {VALID_S3_SSE})")
        if self.kms_key_id is not None:
            if not self.kms_key_id.strip():
                raise BackupConfigError("target.kms_key_id must not be empty")
            if self.sse != "aws:kms":
                raise BackupConfigError("target.kms_key_id requires target.sse='aws:kms'")
        if (self.access_key_id is None) != (self.secret_access_key is None):
            raise BackupConfigError("target.access_key_id and target.secret_access_key must be set together")
        if self.session_token is not None and self.access_key_id is None:
            raise BackupConfigError("target.session_token requires target.access_key_id and target.secret_access_key")
        _expect_int(self.multipart_chunk_size_mb, "target.multipart_chunk_size_mb", minimum=5, maximum=5120)


@dataclass(frozen=True)
class AzureBlobTargetConfig:
    """Write-only-safe Azure Blob Storage / ADLS Gen2 backup target configuration."""

    container: str
    type: Literal["azure-blob"] = "azure-blob"
    prefix: str = ""
    account_name: str | None = None
    account_url: str | None = None
    account_key: SecretRef | None = None
    sas_token: SecretRef | None = None
    connection_string: SecretRef | None = None
    block_size_mb: int = 4
    access_tier: AzureAccessTier | None = None
    encryption_scope: str | None = None
    verify_tls: bool = True
    ca_bundle: Path | None = None

    def __post_init__(self) -> None:
        if self.type != "azure-blob":
            raise BackupConfigError(f"invalid azure-blob target type: {self.type!r}")
        if not self.container or "--" in self.container or not AZURE_CONTAINER_RE.fullmatch(self.container):
            raise BackupConfigError(
                f"invalid target.container {self.container!r}: must be 3-63 lowercase letters, digits, "
                "or single hyphens"
            )
        validate_prefix(self.prefix)
        if self.account_name is not None and not AZURE_ACCOUNT_RE.fullmatch(self.account_name):
            raise BackupConfigError(
                f"invalid target.account_name {self.account_name!r}: must be 3-24 lowercase letters or digits"
            )
        if self.account_url is not None and not (
            self.account_url.startswith("http://") or self.account_url.startswith("https://")
        ):
            raise BackupConfigError(
                f"invalid target.account_url {self.account_url!r}: must start with http:// or https://"
            )
        if self.connection_string is None and self.account_name is None and self.account_url is None:
            raise BackupConfigError(
                "azure-blob target requires target.account_name, target.account_url, or target.connection_string"
            )
        if self.connection_string is not None and (self.account_key is not None or self.sas_token is not None):
            raise BackupConfigError(
                "target.connection_string is mutually exclusive with target.account_key and target.sas_token"
            )
        if self.account_key is not None and self.sas_token is not None:
            raise BackupConfigError("target.account_key and target.sas_token are mutually exclusive")
        _expect_int(self.block_size_mb, "target.block_size_mb", minimum=1, maximum=100)
        if self.access_tier is not None and self.access_tier not in VALID_AZURE_ACCESS_TIERS:
            raise BackupConfigError(
                f"invalid target.access_tier {self.access_tier!r} (expected one of {VALID_AZURE_ACCESS_TIERS})"
            )
        if self.encryption_scope is not None and not self.encryption_scope.strip():
            raise BackupConfigError("target.encryption_scope must not be empty")


type TargetConfig = FilesystemTargetConfig | S3TargetConfig | AzureBlobTargetConfig


@dataclass(frozen=True)
class BackupConfig:
    """Top-level validated backup & restore configuration."""

    source: FusekiSourceConfig = field(default_factory=FusekiSourceConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    target: TargetConfig = field(default_factory=FilesystemTargetConfig)
    log_format: LogFormat = "text"

    def __post_init__(self) -> None:
        if self.log_format not in VALID_LOG_FORMATS:
            raise BackupConfigError(f"invalid log_format {self.log_format!r} (expected one of {VALID_LOG_FORMATS})")


def _read_config_file(path: Path) -> Mapping[str, Any]:
    if not path.is_file():
        raise BackupConfigError(f"config file not found: {path}")
    suffix = path.suffix.lower()
    raw_bytes = path.read_bytes()
    if suffix == ".toml":
        try:
            data = tomllib.loads(raw_bytes.decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise BackupConfigError(f"failed to parse TOML config {path}: {exc}") from exc
    elif suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise BackupConfigError(
                f"cannot read YAML config {path}: PyYAML is not installed (use TOML or install pyyaml)"
            ) from exc
        try:
            data = yaml.safe_load(raw_bytes.decode("utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            raise BackupConfigError(f"failed to parse YAML config {path}: {exc}") from exc
        if data is None:
            data = {}
    else:
        raise BackupConfigError(f"unsupported config file extension {suffix!r} (expected .toml, .yaml, or .yml)")

    if not isinstance(data, Mapping):
        raise BackupConfigError(f"config file {path} root must be a mapping/table")
    return data


def _as_source_mode(raw: str) -> SourceMode:
    if raw == "http-stream":
        return "http-stream"
    if raw == "admin-api":
        return "admin-api"
    if raw == "offline-tdb2":
        return "offline-tdb2"
    raise BackupConfigError(
        f"invalid source.mode {raw!r}{suggest_match(raw, VALID_SOURCE_MODES)} (expected one of {VALID_SOURCE_MODES})"
    )


def _as_compression(raw: str) -> CompressionKind:
    lowered = raw.lower()
    if lowered == "zstd":
        return "zstd"
    if lowered == "gzip":
        return "gzip"
    if lowered == "none":
        return "none"
    raise BackupConfigError(f"invalid pipeline.compression {raw!r} (expected one of {VALID_COMPRESSIONS})")


def _as_encryption(raw: str) -> EncryptionKind:
    lowered = raw.strip().lower()
    if lowered == "none":
        return "none"
    if lowered == "x25519":
        return "x25519"
    if lowered == "aws-kms":
        return "aws-kms"
    raise BackupConfigError(f"invalid pipeline.encryption {raw!r} (expected one of {VALID_ENCRYPTIONS})")


def _as_lock_mode(raw: str, *, context: str = "lock_mode") -> LockMode:
    upper = raw.upper()
    if upper == "NONE":
        return "NONE"
    if upper == "GOVERNANCE":
        return "GOVERNANCE"
    if upper == "COMPLIANCE":
        return "COMPLIANCE"
    raise BackupConfigError(f"invalid {context} {raw!r} (expected one of {VALID_LOCK_MODES})")


def _as_log_format(raw: str) -> LogFormat:
    lowered = raw.lower()
    if lowered == "text":
        return "text"
    if lowered == "json":
        return "json"
    raise BackupConfigError(f"invalid log_format {raw!r} (expected one of {VALID_LOG_FORMATS})")


def _as_target_type(raw: str) -> TargetType:
    lowered = raw.strip().lower()
    if lowered == "filesystem":
        return "filesystem"
    if lowered == "s3":
        return "s3"
    if lowered == "azure-blob":
        return "azure-blob"
    raise BackupConfigError(
        f"invalid target.type {raw!r}{suggest_match(lowered, VALID_TARGET_TYPES)} "
        f"(expected one of {VALID_TARGET_TYPES})"
    )


def _as_azure_access_tier(raw: str) -> AzureAccessTier:
    lowered = raw.strip().lower()
    if lowered == "hot":
        return "Hot"
    if lowered == "cool":
        return "Cool"
    if lowered == "cold":
        return "Cold"
    if lowered == "archive":
        return "Archive"
    raise BackupConfigError(
        f"invalid target.access_tier {raw!r}{suggest_match(raw.strip(), VALID_AZURE_ACCESS_TIERS)} "
        f"(expected one of {VALID_AZURE_ACCESS_TIERS})"
    )


def _as_s3_addressing_style(raw: str) -> S3AddressingStyle:
    lowered = raw.strip().lower()
    if lowered == "auto":
        return "auto"
    if lowered == "path":
        return "path"
    if lowered == "virtual":
        return "virtual"
    raise BackupConfigError(
        f"invalid target.addressing_style {raw!r}{suggest_match(lowered, VALID_S3_ADDRESSING_STYLES)} "
        f"(expected one of {VALID_S3_ADDRESSING_STYLES})"
    )


def _as_s3_sse(raw: str) -> S3SseMode:
    cleaned = raw.strip()
    if cleaned.upper() == "AES256":
        return "AES256"
    if cleaned.lower() == "aws:kms":
        return "aws:kms"
    raise BackupConfigError(f"invalid target.sse {raw!r} (expected one of {VALID_S3_SSE})")


def _parse_retention(raw: Mapping[str, Any]) -> RetentionConfig:
    _reject_unknown_keys(raw, {"timezone", "min_keep_per_dataset", "tiers"}, "retention")
    timezone = str(raw.get("timezone", "UTC"))
    min_keep = _expect_int(raw.get("min_keep_per_dataset", 1), "retention.min_keep_per_dataset", minimum=1)
    if "tiers" not in raw:
        tiers = default_retention_tiers()
    else:
        raw_tiers = raw["tiers"]
        if not isinstance(raw_tiers, list) or not raw_tiers:
            raise BackupConfigError("'retention.tiers' must be a non-empty list of tier mappings")
        parsed_tiers: list[RetentionTier] = []
        allowed_tier_keys = {"name", "match", "retain_days", "keep_count", "lock_mode", "storage_class"}
        for idx, item in enumerate(raw_tiers):
            tmap = _expect_mapping(item, f"retention.tiers[{idx}]")
            _reject_unknown_keys(tmap, allowed_tier_keys, f"retention.tiers[{idx}]")
            if "name" not in tmap or "match" not in tmap or "retain_days" not in tmap:
                raise BackupConfigError(f"retention.tiers[{idx}] requires 'name', 'match', and 'retain_days'")
            keep_count_raw = tmap.get("keep_count")
            keep_count = (
                _expect_int(keep_count_raw, f"retention.tiers[{idx}].keep_count", minimum=1)
                if keep_count_raw is not None
                else None
            )
            lock_mode = _as_lock_mode(str(tmap.get("lock_mode", "NONE")), context=f"retention.tiers[{idx}].lock_mode")
            parsed_tiers.append(
                RetentionTier(
                    name=str(tmap["name"]),
                    match=str(tmap["match"]),
                    retain_days=_expect_int(tmap["retain_days"], f"retention.tiers[{idx}].retain_days", minimum=1),
                    keep_count=keep_count,
                    lock_mode=lock_mode,
                    storage_class=str(tmap.get("storage_class", "STANDARD")).upper(),
                )
            )
        tiers = tuple(parsed_tiers)
    return RetentionConfig(timezone=timezone, min_keep_per_dataset=min_keep, tiers=tiers)


def _parse_source(raw: Mapping[str, Any]) -> FusekiSourceConfig:
    allowed = {
        "mode",
        "url",
        "datasets",
        "all_datasets",
        "host",
        "username",
        "password",
        "admin_username",
        "admin_password",
        "timeout_seconds",
        "verify_tls",
        "ca_bundle",
        "data_volume",
        "data_dir",
        "backup_dir_in_container",
        "image",
        "config_dir",
    }
    _reject_unknown_keys(raw, allowed, "source")
    raw_datasets = raw.get("datasets", ["default"])
    if isinstance(raw_datasets, str):
        datasets = (validate_dataset_name(raw_datasets),)
    elif isinstance(raw_datasets, list):
        datasets = tuple(validate_dataset_name(str(d)) for d in raw_datasets)
    else:
        raise BackupConfigError("'source.datasets' must be a list of dataset names")

    password_ref = (
        SecretRef.parse(str(raw["password"]), allow_direct=False, field_name="source.password")
        if raw.get("password") is not None
        else None
    )
    admin_password_ref = (
        SecretRef.parse(str(raw["admin_password"]), allow_direct=False, field_name="source.admin_password")
        if raw.get("admin_password") is not None
        else None
    )
    return FusekiSourceConfig(
        mode=_as_source_mode(str(raw.get("mode", "http-stream"))),
        url=str(raw.get("url", "http://127.0.0.1:3030")).rstrip("/"),
        datasets=datasets,
        all_datasets=_expect_bool(raw.get("all_datasets", False), "source.all_datasets"),
        username=str(raw.get("username", "backup_user")),
        password=password_ref,
        source_host=sanitize_source_host(str(raw["host"])) if raw.get("host") is not None else None,
        admin_username=str(raw.get("admin_username", "admin")),
        admin_password=admin_password_ref,
        timeout_seconds=_expect_float(raw.get("timeout_seconds", 300.0), "source.timeout_seconds", minimum=1.0),
        verify_tls=_expect_bool(raw.get("verify_tls", True), "source.verify_tls"),
        ca_bundle=Path(str(raw["ca_bundle"])) if raw.get("ca_bundle") is not None else None,
        data_volume=str(raw["data_volume"]) if raw.get("data_volume") is not None else None,
        data_dir=Path(str(raw["data_dir"])) if raw.get("data_dir") is not None else None,
        backup_dir_in_container=str(raw.get("backup_dir_in_container", "/fuseki/data/backups")),
        image=str(raw["image"]) if raw.get("image") is not None else None,
        config_dir=Path(str(raw["config_dir"])) if raw.get("config_dir") is not None else None,
    )


def _parse_pipeline(raw: Mapping[str, Any]) -> PipelineConfig:
    allowed = {
        "compression",
        "compression_level",
        "encryption",
        "chunk_size",
        "x25519_public_key",
        "x25519_private_key",
        "kms_key_id",
        "kms_region",
        "kms_endpoint_url",
        "kms_access_key_id",
        "kms_secret_access_key",
    }
    _reject_unknown_keys(raw, allowed, "pipeline")
    compression = _as_compression(str(raw.get("compression", "zstd")))
    default_level = 6 if compression != "none" else 0
    priv_ref = (
        SecretRef.parse(str(raw["x25519_private_key"]), allow_direct=False, field_name="pipeline.x25519_private_key")
        if raw.get("x25519_private_key") is not None
        else None
    )
    kms_ak = (
        SecretRef.parse(str(raw["kms_access_key_id"]), allow_direct=False, field_name="pipeline.kms_access_key_id")
        if raw.get("kms_access_key_id") is not None
        else None
    )
    kms_sk = (
        SecretRef.parse(
            str(raw["kms_secret_access_key"]), allow_direct=False, field_name="pipeline.kms_secret_access_key"
        )
        if raw.get("kms_secret_access_key") is not None
        else None
    )
    return PipelineConfig(
        compression=compression,
        compression_level=_expect_int(raw.get("compression_level", default_level), "pipeline.compression_level"),
        encryption=_as_encryption(str(raw.get("encryption", "none"))),
        chunk_size=_expect_int(raw.get("chunk_size", 65536), "pipeline.chunk_size", minimum=4096),
        x25519_public_key=str(raw["x25519_public_key"]).strip() if raw.get("x25519_public_key") is not None else None,
        x25519_private_key=priv_ref,
        kms_key_id=str(raw["kms_key_id"]).strip() if raw.get("kms_key_id") is not None else None,
        kms_region=str(raw.get("kms_region", "us-east-1")).strip(),
        kms_endpoint_url=(
            str(raw["kms_endpoint_url"]).strip().rstrip("/") if raw.get("kms_endpoint_url") is not None else None
        ),
        kms_access_key_id=kms_ak,
        kms_secret_access_key=kms_sk,
    )


def _parse_target(raw: Mapping[str, Any]) -> TargetConfig:
    target_type = _as_target_type(str(raw.get("type", "filesystem")))
    if target_type == "filesystem":
        _reject_unknown_keys(raw, {"type", "path", "prefix"}, "target")
        path_raw = raw.get("path", "./backups")
        return FilesystemTargetConfig(
            type="filesystem",
            path=Path(str(path_raw)),
            prefix=validate_prefix(str(raw.get("prefix", ""))),
        )

    if target_type == "azure-blob":
        allowed_azure = {
            "type",
            "container",
            "prefix",
            "account_name",
            "account_url",
            "account_key",
            "sas_token",
            "connection_string",
            "block_size_mb",
            "access_tier",
            "encryption_scope",
            "verify_tls",
            "ca_bundle",
        }
        _reject_unknown_keys(raw, allowed_azure, "target")
        raw_container = raw.get("container")
        if raw_container is None or not str(raw_container).strip():
            raise BackupConfigError("target.container is required when target.type='azure-blob'")
        key_ref = (
            SecretRef.parse(str(raw["account_key"]), allow_direct=False, field_name="target.account_key")
            if raw.get("account_key") is not None
            else None
        )
        sas_ref = (
            SecretRef.parse(str(raw["sas_token"]), allow_direct=False, field_name="target.sas_token")
            if raw.get("sas_token") is not None
            else None
        )
        conn_ref = (
            SecretRef.parse(str(raw["connection_string"]), allow_direct=False, field_name="target.connection_string")
            if raw.get("connection_string") is not None
            else None
        )
        return AzureBlobTargetConfig(
            type="azure-blob",
            container=str(raw_container).strip(),
            prefix=validate_prefix(str(raw.get("prefix", ""))),
            account_name=str(raw["account_name"]).strip() if raw.get("account_name") is not None else None,
            account_url=str(raw["account_url"]).strip().rstrip("/") if raw.get("account_url") is not None else None,
            account_key=key_ref,
            sas_token=sas_ref,
            connection_string=conn_ref,
            block_size_mb=_expect_int(raw.get("block_size_mb", 4), "target.block_size_mb", minimum=1, maximum=100),
            access_tier=_as_azure_access_tier(str(raw["access_tier"])) if raw.get("access_tier") is not None else None,
            encryption_scope=(
                str(raw["encryption_scope"]).strip() if raw.get("encryption_scope") is not None else None
            ),
            verify_tls=_expect_bool(raw.get("verify_tls", True), "target.verify_tls"),
            ca_bundle=Path(str(raw["ca_bundle"])) if raw.get("ca_bundle") is not None else None,
        )

    allowed_s3 = {
        "type",
        "bucket",
        "region",
        "prefix",
        "endpoint_url",
        "addressing_style",
        "sse",
        "kms_key_id",
        "access_key_id",
        "secret_access_key",
        "session_token",
        "multipart_chunk_size_mb",
        "verify_tls",
        "ca_bundle",
    }
    _reject_unknown_keys(raw, allowed_s3, "target")
    raw_bucket = raw.get("bucket")
    if raw_bucket is None or not str(raw_bucket).strip():
        raise BackupConfigError("target.bucket is required when target.type='s3'")
    endpoint_raw = raw.get("endpoint_url")
    sse_raw = raw.get("sse")
    kms_raw = raw.get("kms_key_id")
    ak_ref = (
        SecretRef.parse(str(raw["access_key_id"]), allow_direct=False, field_name="target.access_key_id")
        if raw.get("access_key_id") is not None
        else None
    )
    sk_ref = (
        SecretRef.parse(str(raw["secret_access_key"]), allow_direct=False, field_name="target.secret_access_key")
        if raw.get("secret_access_key") is not None
        else None
    )
    st_ref = (
        SecretRef.parse(str(raw["session_token"]), allow_direct=False, field_name="target.session_token")
        if raw.get("session_token") is not None
        else None
    )
    return S3TargetConfig(
        type="s3",
        bucket=str(raw_bucket).strip(),
        region=str(raw.get("region", "us-east-1")).strip(),
        prefix=validate_prefix(str(raw.get("prefix", ""))),
        endpoint_url=str(endpoint_raw).strip().rstrip("/") if endpoint_raw is not None else None,
        addressing_style=_as_s3_addressing_style(str(raw.get("addressing_style", "auto"))),
        sse=_as_s3_sse(str(sse_raw)) if sse_raw is not None else None,
        kms_key_id=str(kms_raw).strip() if kms_raw is not None else None,
        access_key_id=ak_ref,
        secret_access_key=sk_ref,
        session_token=st_ref,
        multipart_chunk_size_mb=_expect_int(
            raw.get("multipart_chunk_size_mb", 8), "target.multipart_chunk_size_mb", minimum=5, maximum=5120
        ),
        verify_tls=_expect_bool(raw.get("verify_tls", True), "target.verify_tls"),
        ca_bundle=Path(str(raw["ca_bundle"])) if raw.get("ca_bundle") is not None else None,
    )


def _secret_from_env(
    env: Mapping[str, str],
    direct_var: str,
    file_var: str,
    current: SecretRef | None,
) -> SecretRef | None:
    if direct_var in env and env[direct_var].strip():
        return SecretRef.parse(env[direct_var], allow_direct=True, field_name=direct_var)
    if file_var in env and env[file_var].strip():
        raw_path = env[file_var].strip()
        if not raw_path.startswith("file://"):
            raw_path = f"file://{raw_path}"
        return SecretRef.parse(raw_path, allow_direct=False, field_name=file_var)
    return current


def load_backup_config(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> BackupConfig:
    """Load and validate `BackupConfig` with precedence: CLI > `PGFUSEKI_BACKUP_*` env > config file > defaults."""
    eff_env = os.environ if env is None else env
    overrides = dict(cli_overrides or {})

    # 1. File layer (optional)
    effective_config_path = config_path
    if effective_config_path is None and eff_env.get("PGFUSEKI_BACKUP_CONFIG"):
        effective_config_path = Path(eff_env["PGFUSEKI_BACKUP_CONFIG"])

    raw_doc: Mapping[str, Any] = {}
    if effective_config_path is not None:
        raw_doc = _read_config_file(effective_config_path)
        _reject_unknown_keys(raw_doc, {"source", "pipeline", "retention", "target", "log_format"}, "root")

    source = _parse_source(_expect_mapping(raw_doc.get("source", {}), "source"))
    pipeline = _parse_pipeline(_expect_mapping(raw_doc.get("pipeline", {}), "pipeline"))
    retention = _parse_retention(_expect_mapping(raw_doc.get("retention", {}), "retention"))
    raw_target_section = _expect_mapping(raw_doc.get("target", {}), "target")
    has_file_target_type = "type" in raw_target_section
    target = _parse_target(raw_target_section)
    log_format: str = str(raw_doc.get("log_format", "text")).lower()

    # 2. Environment layer (`PGFUSEKI_BACKUP_*`)
    src_mode: str = eff_env.get("PGFUSEKI_BACKUP_SOURCE_MODE") or source.mode
    src_url = (eff_env.get("PGFUSEKI_BACKUP_URL") or source.url).rstrip("/")
    src_datasets = source.datasets
    if eff_env.get("PGFUSEKI_BACKUP_DATASETS"):
        src_datasets = tuple(
            validate_dataset_name(part) for part in eff_env["PGFUSEKI_BACKUP_DATASETS"].split(",") if part.strip()
        )
    src_all_ds = (
        _parse_bool_env(eff_env["PGFUSEKI_BACKUP_ALL_DATASETS"], "PGFUSEKI_BACKUP_ALL_DATASETS")
        if "PGFUSEKI_BACKUP_ALL_DATASETS" in eff_env and eff_env["PGFUSEKI_BACKUP_ALL_DATASETS"].strip()
        else source.all_datasets
    )
    src_user = eff_env.get("PGFUSEKI_BACKUP_USERNAME") or source.username
    src_password = _secret_from_env(
        eff_env, "PGFUSEKI_BACKUP_PASSWORD", "PGFUSEKI_BACKUP_PASSWORD_FILE", source.password
    )
    src_admin_user = eff_env.get("PGFUSEKI_BACKUP_ADMIN_USERNAME") or source.admin_username
    src_admin_password = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_ADMIN_PASSWORD",
        "PGFUSEKI_BACKUP_ADMIN_PASSWORD_FILE",
        source.admin_password,
    )
    src_timeout = (
        float(eff_env["PGFUSEKI_BACKUP_TIMEOUT"]) if eff_env.get("PGFUSEKI_BACKUP_TIMEOUT") else source.timeout_seconds
    )
    src_verify_tls = (
        _parse_bool_env(eff_env["PGFUSEKI_BACKUP_VERIFY_TLS"], "PGFUSEKI_BACKUP_VERIFY_TLS")
        if "PGFUSEKI_BACKUP_VERIFY_TLS" in eff_env and eff_env["PGFUSEKI_BACKUP_VERIFY_TLS"].strip()
        else source.verify_tls
    )
    src_ca_bundle = (
        Path(eff_env["PGFUSEKI_BACKUP_CA_BUNDLE"]) if eff_env.get("PGFUSEKI_BACKUP_CA_BUNDLE") else source.ca_bundle
    )
    src_host = (
        sanitize_source_host(eff_env["PGFUSEKI_BACKUP_SOURCE_HOST"])
        if eff_env.get("PGFUSEKI_BACKUP_SOURCE_HOST")
        else source.source_host
    )
    src_volume = eff_env.get("PGFUSEKI_BACKUP_DATA_VOLUME") or source.data_volume
    src_data_dir = (
        Path(eff_env["PGFUSEKI_BACKUP_DATA_DIR"]) if eff_env.get("PGFUSEKI_BACKUP_DATA_DIR") else source.data_dir
    )
    src_image = eff_env.get("PGFUSEKI_BACKUP_IMAGE") or source.image
    src_config_dir = (
        Path(eff_env["PGFUSEKI_BACKUP_CONFIG_DIR"]) if eff_env.get("PGFUSEKI_BACKUP_CONFIG_DIR") else source.config_dir
    )

    pipe_comp: str = (eff_env.get("PGFUSEKI_BACKUP_COMPRESSION") or pipeline.compression).lower()
    pipe_level = (
        _parse_int_env(eff_env["PGFUSEKI_BACKUP_COMPRESSION_LEVEL"], "PGFUSEKI_BACKUP_COMPRESSION_LEVEL")
        if eff_env.get("PGFUSEKI_BACKUP_COMPRESSION_LEVEL")
        else pipeline.compression_level
    )
    pipe_enc: str = (eff_env.get("PGFUSEKI_BACKUP_ENCRYPTION") or pipeline.encryption).lower()
    pipe_chunk = (
        _parse_int_env(eff_env["PGFUSEKI_BACKUP_CHUNK_SIZE"], "PGFUSEKI_BACKUP_CHUNK_SIZE", minimum=4096)
        if eff_env.get("PGFUSEKI_BACKUP_CHUNK_SIZE")
        else pipeline.chunk_size
    )
    pipe_x25519_pub = (
        eff_env["PGFUSEKI_BACKUP_X25519_PUBLIC_KEY"].strip()
        if eff_env.get("PGFUSEKI_BACKUP_X25519_PUBLIC_KEY")
        else pipeline.x25519_public_key
    )
    pipe_x25519_priv = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_X25519_PRIVATE_KEY",
        "PGFUSEKI_BACKUP_X25519_PRIVATE_KEY_FILE",
        pipeline.x25519_private_key,
    )
    pipe_kms_key_id = (
        eff_env["PGFUSEKI_BACKUP_KMS_KEY_ID"].strip()
        if eff_env.get("PGFUSEKI_BACKUP_KMS_KEY_ID")
        else pipeline.kms_key_id
    )
    pipe_kms_region = (
        eff_env["PGFUSEKI_BACKUP_KMS_REGION"].strip()
        if eff_env.get("PGFUSEKI_BACKUP_KMS_REGION")
        else pipeline.kms_region
    )
    pipe_kms_endpoint = (
        eff_env["PGFUSEKI_BACKUP_KMS_ENDPOINT_URL"].strip().rstrip("/")
        if eff_env.get("PGFUSEKI_BACKUP_KMS_ENDPOINT_URL")
        else pipeline.kms_endpoint_url
    )
    pipe_kms_ak = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_KMS_ACCESS_KEY_ID",
        "PGFUSEKI_BACKUP_KMS_ACCESS_KEY_ID_FILE",
        pipeline.kms_access_key_id,
    )
    pipe_kms_sk = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_KMS_SECRET_ACCESS_KEY",
        "PGFUSEKI_BACKUP_KMS_SECRET_ACCESS_KEY_FILE",
        pipeline.kms_secret_access_key,
    )

    fs_base = target if isinstance(target, FilesystemTargetConfig) else FilesystemTargetConfig(prefix=target.prefix)
    s3_base = target if isinstance(target, S3TargetConfig) else None
    az_base = target if isinstance(target, AzureBlobTargetConfig) else None

    tgt_path = (
        Path(eff_env["PGFUSEKI_BACKUP_TARGET_DIR"]) if eff_env.get("PGFUSEKI_BACKUP_TARGET_DIR") else fs_base.path
    )
    tgt_prefix = (
        validate_prefix(eff_env["PGFUSEKI_BACKUP_TARGET_PREFIX"])
        if "PGFUSEKI_BACKUP_TARGET_PREFIX" in eff_env and eff_env["PGFUSEKI_BACKUP_TARGET_PREFIX"].strip()
        else target.prefix
    )

    s3_bucket = (eff_env.get("PGFUSEKI_BACKUP_S3_BUCKET") or (s3_base.bucket if s3_base else "")).strip()
    s3_region = (eff_env.get("PGFUSEKI_BACKUP_S3_REGION") or (s3_base.region if s3_base else "us-east-1")).strip()
    s3_endpoint = (
        eff_env["PGFUSEKI_BACKUP_S3_ENDPOINT_URL"].strip().rstrip("/")
        if eff_env.get("PGFUSEKI_BACKUP_S3_ENDPOINT_URL")
        else (s3_base.endpoint_url if s3_base else None)
    )
    s3_addressing_style: str = (
        eff_env["PGFUSEKI_BACKUP_S3_ADDRESSING_STYLE"]
        if eff_env.get("PGFUSEKI_BACKUP_S3_ADDRESSING_STYLE")
        else (s3_base.addressing_style if s3_base else "auto")
    )
    s3_sse_raw: str | None = (
        eff_env["PGFUSEKI_BACKUP_S3_SSE"]
        if eff_env.get("PGFUSEKI_BACKUP_S3_SSE")
        else (s3_base.sse if s3_base else None)
    )
    s3_kms_key_id: str | None = (
        eff_env["PGFUSEKI_BACKUP_S3_KMS_KEY_ID"].strip()
        if eff_env.get("PGFUSEKI_BACKUP_S3_KMS_KEY_ID")
        else (s3_base.kms_key_id if s3_base else None)
    )
    s3_access_key_id = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_S3_ACCESS_KEY_ID",
        "PGFUSEKI_BACKUP_S3_ACCESS_KEY_ID_FILE",
        s3_base.access_key_id if s3_base else None,
    )
    s3_secret_access_key = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_S3_SECRET_ACCESS_KEY",
        "PGFUSEKI_BACKUP_S3_SECRET_ACCESS_KEY_FILE",
        s3_base.secret_access_key if s3_base else None,
    )
    s3_session_token = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_S3_SESSION_TOKEN",
        "PGFUSEKI_BACKUP_S3_SESSION_TOKEN_FILE",
        s3_base.session_token if s3_base else None,
    )
    s3_chunk_mb = (
        _parse_int_env(
            eff_env["PGFUSEKI_BACKUP_S3_MULTIPART_CHUNK_SIZE_MB"],
            "PGFUSEKI_BACKUP_S3_MULTIPART_CHUNK_SIZE_MB",
            minimum=5,
            maximum=5120,
        )
        if eff_env.get("PGFUSEKI_BACKUP_S3_MULTIPART_CHUNK_SIZE_MB")
        else (s3_base.multipart_chunk_size_mb if s3_base else 8)
    )
    s3_verify_tls = (
        _parse_bool_env(eff_env["PGFUSEKI_BACKUP_S3_VERIFY_TLS"], "PGFUSEKI_BACKUP_S3_VERIFY_TLS")
        if "PGFUSEKI_BACKUP_S3_VERIFY_TLS" in eff_env and eff_env["PGFUSEKI_BACKUP_S3_VERIFY_TLS"].strip()
        else (s3_base.verify_tls if s3_base else True)
    )
    s3_ca_bundle = (
        Path(eff_env["PGFUSEKI_BACKUP_S3_CA_BUNDLE"])
        if eff_env.get("PGFUSEKI_BACKUP_S3_CA_BUNDLE")
        else (s3_base.ca_bundle if s3_base else None)
    )

    az_container = (eff_env.get("PGFUSEKI_BACKUP_AZURE_CONTAINER") or (az_base.container if az_base else "")).strip()
    az_account_name_raw = (
        eff_env.get("PGFUSEKI_BACKUP_AZURE_ACCOUNT_NAME")
        or eff_env.get("AZURE_STORAGE_ACCOUNT")
        or (az_base.account_name if az_base else None)
    )
    az_account_name = az_account_name_raw.strip() if az_account_name_raw else None
    az_account_url = (
        eff_env["PGFUSEKI_BACKUP_AZURE_ACCOUNT_URL"].strip().rstrip("/")
        if eff_env.get("PGFUSEKI_BACKUP_AZURE_ACCOUNT_URL")
        else (az_base.account_url if az_base else None)
    )
    az_account_key = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_AZURE_ACCOUNT_KEY",
        "PGFUSEKI_BACKUP_AZURE_ACCOUNT_KEY_FILE",
        az_base.account_key if az_base else None,
    )
    if az_account_key is None and eff_env.get("AZURE_STORAGE_KEY", "").strip():
        az_account_key = SecretRef.parse(
            eff_env["AZURE_STORAGE_KEY"], allow_direct=True, field_name="AZURE_STORAGE_KEY"
        )
    az_sas_token = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_AZURE_SAS_TOKEN",
        "PGFUSEKI_BACKUP_AZURE_SAS_TOKEN_FILE",
        az_base.sas_token if az_base else None,
    )
    az_conn_str = _secret_from_env(
        eff_env,
        "PGFUSEKI_BACKUP_AZURE_CONNECTION_STRING",
        "PGFUSEKI_BACKUP_AZURE_CONNECTION_STRING_FILE",
        az_base.connection_string if az_base else None,
    )
    az_block_size_mb = (
        _parse_int_env(
            eff_env["PGFUSEKI_BACKUP_AZURE_BLOCK_SIZE_MB"],
            "PGFUSEKI_BACKUP_AZURE_BLOCK_SIZE_MB",
            minimum=1,
            maximum=100,
        )
        if eff_env.get("PGFUSEKI_BACKUP_AZURE_BLOCK_SIZE_MB")
        else (az_base.block_size_mb if az_base else 4)
    )
    az_access_tier_raw: str | None = (
        eff_env["PGFUSEKI_BACKUP_AZURE_ACCESS_TIER"]
        if eff_env.get("PGFUSEKI_BACKUP_AZURE_ACCESS_TIER")
        else (az_base.access_tier if az_base else None)
    )
    az_encryption_scope: str | None = (
        eff_env["PGFUSEKI_BACKUP_AZURE_ENCRYPTION_SCOPE"].strip()
        if eff_env.get("PGFUSEKI_BACKUP_AZURE_ENCRYPTION_SCOPE")
        else (az_base.encryption_scope if az_base else None)
    )
    az_verify_tls = (
        _parse_bool_env(eff_env["PGFUSEKI_BACKUP_AZURE_VERIFY_TLS"], "PGFUSEKI_BACKUP_AZURE_VERIFY_TLS")
        if "PGFUSEKI_BACKUP_AZURE_VERIFY_TLS" in eff_env and eff_env["PGFUSEKI_BACKUP_AZURE_VERIFY_TLS"].strip()
        else (az_base.verify_tls if az_base else True)
    )
    az_ca_bundle = (
        Path(eff_env["PGFUSEKI_BACKUP_AZURE_CA_BUNDLE"])
        if eff_env.get("PGFUSEKI_BACKUP_AZURE_CA_BUNDLE")
        else (az_base.ca_bundle if az_base else None)
    )

    tgt_type_raw: str | None = (
        eff_env["PGFUSEKI_BACKUP_TARGET_TYPE"]
        if eff_env.get("PGFUSEKI_BACKUP_TARGET_TYPE")
        else (target.type if has_file_target_type else None)
    )
    ret_tz = eff_env.get("PGFUSEKI_BACKUP_TIMEZONE") or retention.timezone
    ret_default_tier: str | None = (
        eff_env["PGFUSEKI_BACKUP_TIER"].strip() if eff_env.get("PGFUSEKI_BACKUP_TIER") else retention.default_tier
    )
    if eff_env.get("PGFUSEKI_BACKUP_LOG_FORMAT"):
        log_format = eff_env["PGFUSEKI_BACKUP_LOG_FORMAT"].strip().lower()

    # 3. CLI overrides (highest priority)
    if overrides.get("source_mode"):
        src_mode = str(overrides["source_mode"])
    if overrides.get("url"):
        src_url = str(overrides["url"]).rstrip("/")
    if overrides.get("datasets"):
        src_datasets = tuple(validate_dataset_name(str(d)) for d in overrides["datasets"])
    if overrides.get("all_datasets") is not None:
        src_all_ds = bool(overrides["all_datasets"])
    if overrides.get("username"):
        src_user = str(overrides["username"])
    if overrides.get("password_ref"):
        src_password = SecretRef.parse(str(overrides["password_ref"]), allow_direct=False, field_name="--password-ref")
    if overrides.get("admin_username"):
        src_admin_user = str(overrides["admin_username"])
    if overrides.get("admin_password_ref"):
        src_admin_password = SecretRef.parse(
            str(overrides["admin_password_ref"]), allow_direct=False, field_name="--admin-password-ref"
        )
    if overrides.get("timeout_seconds") is not None:
        src_timeout = float(overrides["timeout_seconds"])
    if overrides.get("verify_tls") is not None:
        src_verify_tls = bool(overrides["verify_tls"])
    if overrides.get("ca_bundle") is not None:
        src_ca_bundle = Path(str(overrides["ca_bundle"]))
    if overrides.get("data_volume") is not None:
        src_volume = str(overrides["data_volume"])
        src_data_dir = None
    if overrides.get("data_dir") is not None:
        src_data_dir = Path(str(overrides["data_dir"]))
        src_volume = None
    if overrides.get("image") is not None:
        src_image = str(overrides["image"])
    if overrides.get("source_host") is not None:
        src_host = sanitize_source_host(str(overrides["source_host"]))
    if overrides.get("config_dir") is not None:
        src_config_dir = Path(str(overrides["config_dir"]))

    if overrides.get("compression"):
        pipe_comp = str(overrides["compression"]).lower()
    if overrides.get("compression_level") is not None:
        pipe_level = int(overrides["compression_level"])
    if overrides.get("encryption"):
        pipe_enc = str(overrides["encryption"]).lower()
    if overrides.get("x25519_public_key") is not None:
        pipe_x25519_pub = str(overrides["x25519_public_key"]).strip()
    if overrides.get("x25519_private_key_ref") is not None:
        pipe_x25519_priv = SecretRef.parse(
            str(overrides["x25519_private_key_ref"]), allow_direct=False, field_name="--x25519-private-key-ref"
        )
    if overrides.get("kms_key_id") is not None:
        pipe_kms_key_id = str(overrides["kms_key_id"]).strip()
    if overrides.get("kms_region") is not None:
        pipe_kms_region = str(overrides["kms_region"]).strip()
    if overrides.get("kms_endpoint_url") is not None:
        pipe_kms_endpoint = str(overrides["kms_endpoint_url"]).strip().rstrip("/")
    if overrides.get("chunk_size") is not None:
        pipe_chunk = int(overrides["chunk_size"])

    if overrides.get("target_type") is not None:
        tgt_type_raw = str(overrides["target_type"])
    if overrides.get("target_dir") is not None:
        tgt_path = Path(str(overrides["target_dir"]))
    if overrides.get("target_prefix") is not None:
        tgt_prefix = validate_prefix(str(overrides["target_prefix"]))
    if overrides.get("s3_bucket") is not None:
        s3_bucket = str(overrides["s3_bucket"]).strip()
    if overrides.get("s3_region") is not None:
        s3_region = str(overrides["s3_region"]).strip()
    if overrides.get("s3_endpoint_url") is not None:
        s3_endpoint = str(overrides["s3_endpoint_url"]).strip().rstrip("/")
    if overrides.get("s3_addressing_style") is not None:
        s3_addressing_style = str(overrides["s3_addressing_style"])
    if overrides.get("s3_sse") is not None:
        s3_sse_raw = str(overrides["s3_sse"])
    if overrides.get("s3_kms_key_id") is not None:
        s3_kms_key_id = str(overrides["s3_kms_key_id"]).strip()
    if overrides.get("s3_access_key_id_ref") is not None:
        s3_access_key_id = SecretRef.parse(
            str(overrides["s3_access_key_id_ref"]), allow_direct=False, field_name="--s3-access-key-id-ref"
        )
    if overrides.get("s3_secret_access_key_ref") is not None:
        s3_secret_access_key = SecretRef.parse(
            str(overrides["s3_secret_access_key_ref"]), allow_direct=False, field_name="--s3-secret-access-key-ref"
        )
    if overrides.get("s3_session_token_ref") is not None:
        s3_session_token = SecretRef.parse(
            str(overrides["s3_session_token_ref"]), allow_direct=False, field_name="--s3-session-token-ref"
        )
    if overrides.get("s3_multipart_chunk_size_mb") is not None:
        s3_chunk_mb = int(overrides["s3_multipart_chunk_size_mb"])
    if overrides.get("s3_verify_tls") is not None:
        s3_verify_tls = bool(overrides["s3_verify_tls"])
    if overrides.get("s3_ca_bundle") is not None:
        s3_ca_bundle = Path(str(overrides["s3_ca_bundle"]))
    if overrides.get("azure_container") is not None:
        az_container = str(overrides["azure_container"]).strip()
    if overrides.get("azure_account_name") is not None:
        az_account_name = str(overrides["azure_account_name"]).strip()
    if overrides.get("azure_account_url") is not None:
        az_account_url = str(overrides["azure_account_url"]).strip().rstrip("/")
    if overrides.get("azure_account_key_ref") is not None:
        az_account_key = SecretRef.parse(
            str(overrides["azure_account_key_ref"]), allow_direct=False, field_name="--azure-account-key-ref"
        )
    if overrides.get("azure_sas_token_ref") is not None:
        az_sas_token = SecretRef.parse(
            str(overrides["azure_sas_token_ref"]), allow_direct=False, field_name="--azure-sas-token-ref"
        )
    if overrides.get("azure_connection_string_ref") is not None:
        az_conn_str = SecretRef.parse(
            str(overrides["azure_connection_string_ref"]),
            allow_direct=False,
            field_name="--azure-connection-string-ref",
        )
    if overrides.get("azure_block_size_mb") is not None:
        az_block_size_mb = int(overrides["azure_block_size_mb"])
    if overrides.get("azure_access_tier") is not None:
        az_access_tier_raw = str(overrides["azure_access_tier"])
    if overrides.get("azure_encryption_scope") is not None:
        az_encryption_scope = str(overrides["azure_encryption_scope"]).strip()
    if overrides.get("azure_verify_tls") is not None:
        az_verify_tls = bool(overrides["azure_verify_tls"])
    if overrides.get("azure_ca_bundle") is not None:
        az_ca_bundle = Path(str(overrides["azure_ca_bundle"]))
    if overrides.get("tier") is not None:
        ret_default_tier = str(overrides["tier"]).strip() or None
    if overrides.get("log_format"):
        log_format = str(overrides["log_format"]).lower()

    final_source = FusekiSourceConfig(
        mode=_as_source_mode(src_mode),
        url=src_url,
        datasets=src_datasets,
        all_datasets=src_all_ds,
        username=src_user,
        password=src_password,
        admin_username=src_admin_user,
        admin_password=src_admin_password,
        timeout_seconds=src_timeout,
        verify_tls=src_verify_tls,
        source_host=src_host,
        ca_bundle=src_ca_bundle,
        data_volume=src_volume,
        data_dir=src_data_dir,
        backup_dir_in_container=source.backup_dir_in_container,
        image=src_image,
        config_dir=src_config_dir,
    )
    final_pipeline = PipelineConfig(
        compression=_as_compression(pipe_comp),
        compression_level=pipe_level,
        encryption=_as_encryption(pipe_enc),
        chunk_size=pipe_chunk,
        x25519_public_key=pipe_x25519_pub,
        x25519_private_key=pipe_x25519_priv,
        kms_key_id=pipe_kms_key_id,
        kms_region=pipe_kms_region,
        kms_endpoint_url=pipe_kms_endpoint,
        kms_access_key_id=pipe_kms_ak,
        kms_secret_access_key=pipe_kms_sk,
    )
    final_retention = RetentionConfig(
        timezone=ret_tz,
        min_keep_per_dataset=retention.min_keep_per_dataset,
        tiers=retention.tiers,
        default_tier=ret_default_tier,
    )
    if tgt_type_raw is not None:
        eff_target_type = _as_target_type(tgt_type_raw)
    elif az_container:
        eff_target_type = "azure-blob"
    elif s3_bucket:
        eff_target_type = "s3"
    else:
        eff_target_type = "filesystem"

    final_target: TargetConfig
    if eff_target_type == "filesystem":
        final_target = FilesystemTargetConfig(type="filesystem", path=tgt_path, prefix=tgt_prefix)
    elif eff_target_type == "s3":
        if not s3_bucket:
            raise BackupConfigError("target.bucket is required when target.type='s3'")
        final_target = S3TargetConfig(
            type="s3",
            bucket=s3_bucket,
            region=s3_region,
            prefix=tgt_prefix,
            endpoint_url=s3_endpoint,
            addressing_style=_as_s3_addressing_style(s3_addressing_style),
            sse=_as_s3_sse(s3_sse_raw) if s3_sse_raw is not None else None,
            kms_key_id=s3_kms_key_id,
            access_key_id=s3_access_key_id,
            secret_access_key=s3_secret_access_key,
            session_token=s3_session_token,
            multipart_chunk_size_mb=s3_chunk_mb,
            verify_tls=s3_verify_tls,
            ca_bundle=s3_ca_bundle,
        )
    else:
        if not az_container:
            raise BackupConfigError("target.container is required when target.type='azure-blob'")
        final_target = AzureBlobTargetConfig(
            type="azure-blob",
            container=az_container,
            prefix=tgt_prefix,
            account_name=az_account_name,
            account_url=az_account_url,
            account_key=az_account_key,
            sas_token=az_sas_token,
            connection_string=az_conn_str,
            block_size_mb=az_block_size_mb,
            access_tier=_as_azure_access_tier(az_access_tier_raw) if az_access_tier_raw is not None else None,
            encryption_scope=az_encryption_scope,
            verify_tls=az_verify_tls,
            ca_bundle=az_ca_bundle,
        )
    return BackupConfig(
        source=final_source,
        pipeline=final_pipeline,
        retention=final_retention,
        target=final_target,
        log_format=_as_log_format(log_format),
    )
