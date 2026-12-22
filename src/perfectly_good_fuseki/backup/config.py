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

VALID_SOURCE_MODES = ("http-stream", "admin-api", "offline-tdb2")
VALID_COMPRESSIONS = ("zstd", "gzip", "none")
VALID_ENCRYPTIONS = ("none",)
VALID_LOCK_MODES = ("NONE", "GOVERNANCE", "COMPLIANCE")
VALID_TARGET_TYPES = ("filesystem",)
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
type EncryptionKind = Literal["none"]
type LockMode = Literal["NONE", "GOVERNANCE", "COMPLIANCE"]
type TargetType = Literal["filesystem"]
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


@dataclass(frozen=True)
class PipelineConfig:
    """Streaming compression, encryption, and chunking settings."""

    compression: CompressionKind = "zstd"
    compression_level: int = 6
    encryption: EncryptionKind = "none"
    chunk_size: int = 65536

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
                f"invalid pipeline.encryption {self.encryption!r} (supported in this version: {VALID_ENCRYPTIONS})"
            )
        _expect_int(self.chunk_size, "pipeline.chunk_size", minimum=4096)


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


type TargetConfig = FilesystemTargetConfig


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
    lowered = raw.lower()
    if lowered == "none":
        return "none"
    raise BackupConfigError(f"invalid pipeline.encryption {raw!r} (supported in this version: {VALID_ENCRYPTIONS})")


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
    allowed = {"compression", "compression_level", "encryption", "chunk_size"}
    _reject_unknown_keys(raw, allowed, "pipeline")
    compression = _as_compression(str(raw.get("compression", "zstd")))
    default_level = 6 if compression != "none" else 0
    return PipelineConfig(
        compression=compression,
        compression_level=_expect_int(raw.get("compression_level", default_level), "pipeline.compression_level"),
        encryption=_as_encryption(str(raw.get("encryption", "none"))),
        chunk_size=_expect_int(raw.get("chunk_size", 65536), "pipeline.chunk_size", minimum=4096),
    )


def _parse_target(raw: Mapping[str, Any]) -> TargetConfig:
    target_type = str(raw.get("type", "filesystem")).lower()
    if target_type not in VALID_TARGET_TYPES:
        raise BackupConfigError(
            f"invalid target.type {target_type!r}{suggest_match(target_type, VALID_TARGET_TYPES)} "
            f"(expected one of {VALID_TARGET_TYPES})"
        )
    _reject_unknown_keys(raw, {"type", "path", "prefix"}, "target")
    path_raw = raw.get("path", "./backups")
    return FilesystemTargetConfig(
        type="filesystem",
        path=Path(str(path_raw)),
        prefix=validate_prefix(str(raw.get("prefix", ""))),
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
    target = _parse_target(_expect_mapping(raw_doc.get("target", {}), "target"))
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

    tgt_path = Path(eff_env["PGFUSEKI_BACKUP_TARGET_DIR"]) if eff_env.get("PGFUSEKI_BACKUP_TARGET_DIR") else target.path
    tgt_prefix = (
        validate_prefix(eff_env["PGFUSEKI_BACKUP_TARGET_PREFIX"])
        if "PGFUSEKI_BACKUP_TARGET_PREFIX" in eff_env and eff_env["PGFUSEKI_BACKUP_TARGET_PREFIX"].strip()
        else target.prefix
    )

    ret_tz = eff_env.get("PGFUSEKI_BACKUP_TIMEZONE") or retention.timezone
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
    if overrides.get("config_dir") is not None:
        src_config_dir = Path(str(overrides["config_dir"]))

    if overrides.get("compression"):
        pipe_comp = str(overrides["compression"]).lower()
    if overrides.get("compression_level") is not None:
        pipe_level = int(overrides["compression_level"])
    if overrides.get("encryption"):
        pipe_enc = str(overrides["encryption"]).lower()
    if overrides.get("chunk_size") is not None:
        pipe_chunk = int(overrides["chunk_size"])

    if overrides.get("target_dir") is not None:
        tgt_path = Path(str(overrides["target_dir"]))
    if overrides.get("target_prefix") is not None:
        tgt_prefix = validate_prefix(str(overrides["target_prefix"]))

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
    )
    final_retention = RetentionConfig(
        timezone=ret_tz,
        min_keep_per_dataset=retention.min_keep_per_dataset,
        tiers=retention.tiers,
    )
    final_target = FilesystemTargetConfig(type="filesystem", path=tgt_path, prefix=tgt_prefix)
    return BackupConfig(
        source=final_source,
        pipeline=final_pipeline,
        retention=final_retention,
        target=final_target,
        log_format=_as_log_format(log_format),
    )
