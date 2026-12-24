"""Pluggable `BackupTarget` protocol and atomic `FilesystemBackupTarget` implementation."""

import contextlib
import errno
import os
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from perfectly_good_fuseki.backup.config import (
    AzureBlobTargetConfig,
    FilesystemTargetConfig,
    S3TargetConfig,
    TargetConfig,
    validate_dataset_name,
)
from perfectly_good_fuseki.backup.manifest import (
    MANIFEST_SUFFIX,
    BackupManifest,
    ManifestError,
    sanitize_object_key,
)


class TargetError(RuntimeError):
    """Raised when a backup storage target operation fails."""


@dataclass(frozen=True)
class PutObjectMetadata:
    """Storage metadata passed to every `BackupTarget` write (tags, WORM lock, storage class)."""

    content_type: str
    tier: str
    dataset: str
    retain_until: datetime | None = None
    lock_mode: str = "NONE"
    storage_class: str = "STANDARD"
    extra_tags: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BackupEntry:
    """Discovered backup manifest entry returned by `BackupTarget.list_manifests`."""

    manifest_key: str
    payload_key: str
    manifest: BackupManifest


class BackupTarget(Protocol):
    """Write-only-safe backup & restore storage backend contract.

    Notice `delete` is intentionally absent from this protocol: cloud WORM backup runners must never
    require delete permissions. Optional non-WORM pruning lives in a separate interface (`#33`).
    """

    @property
    def target_type(self) -> str: ...

    @property
    def prefix(self) -> str: ...

    def put_stream(self, key: str, chunks: Iterable[bytes], metadata: PutObjectMetadata) -> int: ...

    def put_bytes(self, key: str, data: bytes, metadata: PutObjectMetadata) -> int: ...

    def get_stream(self, key: str, *, chunk_size: int = 65536) -> Iterator[bytes]: ...

    def get_bytes(self, key: str) -> bytes: ...

    def list_manifests(self, *, dataset: str | None = None) -> list[BackupEntry]: ...


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync so atomic renames survive sudden power loss."""
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


class FilesystemBackupTarget:
    """Create-only atomic filesystem backup target using temp-file + `fsync` + hard-link commit."""

    def __init__(self, root: Path, *, prefix: str = "") -> None:
        self._root = root.resolve()
        self._prefix = prefix

    @property
    def target_type(self) -> str:
        return "filesystem"

    @property
    def root(self) -> Path:
        return self._root

    @property
    def prefix(self) -> str:
        return self._prefix

    def _resolve_path(self, key: str) -> Path:
        safe_key = sanitize_object_key(key)
        dest = (self._root / safe_key).resolve()
        try:
            dest.relative_to(self._root)
        except ValueError as exc:
            raise TargetError(f"object key escapes target root: {key!r}") from exc
        return dest

    def put_stream(self, key: str, chunks: Iterable[bytes], metadata: PutObjectMetadata) -> int:
        _ = metadata  # Filesystem target records tier/retention inside the companion JSON manifest.
        dest = self._resolve_path(key)
        if dest.exists():
            raise TargetError(f"backup object already exists (create-only): {key!r} ({dest})")
        dest.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        tmp_path: Path | None = None
        try:
            fd, raw_tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=str(dest.parent))
            tmp_path = Path(raw_tmp)
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "wb") as handle:
                for chunk in chunks:
                    if chunk:
                        handle.write(chunk)
                        total += len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp_path, dest)
            except FileExistsError as exc:
                raise TargetError(f"backup object already exists (create-only): {key!r} ({dest})") from exc
            except OSError as exc:
                if exc.errno in {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV}:
                    if dest.exists():
                        raise TargetError(f"backup object already exists (create-only): {key!r} ({dest})") from exc
                    os.replace(tmp_path, dest)
                    tmp_path = None
                else:
                    raise
            else:
                tmp_path.unlink()
                tmp_path = None
            _fsync_directory(dest.parent)
            return total
        except TargetError:
            raise
        except OSError as exc:
            raise TargetError(f"failed to write backup object {key!r} to {dest}: {exc}") from exc
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def put_bytes(self, key: str, data: bytes, metadata: PutObjectMetadata) -> int:
        return self.put_stream(key, (data,), metadata)

    def get_stream(self, key: str, *, chunk_size: int = 65536) -> Iterator[bytes]:
        src = self._resolve_path(key)
        if not src.is_file():
            raise TargetError(f"backup object not found: {key!r} ({src})")
        try:
            with src.open("rb") as handle:
                while True:
                    chunk = handle.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
        except OSError as exc:
            raise TargetError(f"failed to read backup object {key!r}: {exc}") from exc

    def get_bytes(self, key: str) -> bytes:
        return b"".join(self.get_stream(key))

    def list_manifests(self, *, dataset: str | None = None) -> list[BackupEntry]:
        filter_ds = validate_dataset_name(dataset) if dataset is not None else None
        base_dir = (self._root / self._prefix) if self._prefix else self._root
        if not base_dir.exists():
            return []

        entries: list[BackupEntry] = []
        for path in base_dir.rglob(f"*{MANIFEST_SUFFIX}"):
            if not path.is_file():
                continue
            rel_key = path.relative_to(self._root).as_posix()
            fallback_payload = rel_key[: -len(MANIFEST_SUFFIX)]
            try:
                manifest = BackupManifest.from_json_bytes(
                    path.read_bytes(),
                    fallback_payload_key=fallback_payload,
                )
            except (OSError, ManifestError) as exc:
                raise TargetError(f"failed to load manifest {rel_key!r}: {exc}") from exc
            if filter_ds is not None and manifest.dataset != filter_ds:
                continue
            payload_key = manifest.payload_key or fallback_payload
            entries.append(BackupEntry(manifest_key=rel_key, payload_key=payload_key, manifest=manifest))

        entries.sort(key=lambda e: (e.manifest.created_at_dt, e.manifest_key), reverse=True)
        return entries

    def payload_is_usable(self, entry: BackupEntry) -> bool:
        """Return True iff the local payload exists as a regular file matching `manifest.payload_bytes`."""
        try:
            path = self._resolve_path(entry.payload_key)
            if not path.is_file():
                return False
            return path.stat().st_size == entry.manifest.payload_bytes
        except TargetError, OSError:
            return False

    def delete_object(self, key: str) -> None:
        """Delete a single object from the local filesystem target and prune empty parent dirs."""
        target_path = self._resolve_path(key)
        try:
            if target_path.exists():
                target_path.unlink()
        except OSError as exc:
            raise TargetError(f"failed to delete backup object {key!r} ({target_path}): {exc}") from exc

        parent = target_path.parent
        while parent != self._root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def create_target(cfg: TargetConfig) -> BackupTarget:
    """Instantiate the configured `BackupTarget` adapter."""
    if isinstance(cfg, FilesystemTargetConfig):
        return FilesystemBackupTarget(cfg.path, prefix=cfg.prefix)
    if isinstance(cfg, S3TargetConfig):
        from perfectly_good_fuseki.backup.s3_target import S3BackupTarget

        return S3BackupTarget(cfg)
    if isinstance(cfg, AzureBlobTargetConfig):
        from perfectly_good_fuseki.backup.azure_target import AzureBlobBackupTarget

        return AzureBlobBackupTarget(cfg)
    raise TargetError(f"unsupported target configuration: {cfg!r}")
