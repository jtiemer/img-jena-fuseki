"""Write-only-safe Azure Blob Storage / ADLS Gen2 `BackupTarget` implementation with WORM immutability (#34)."""

import base64
import contextlib
import importlib
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC
from typing import Any

from perfectly_good_fuseki.backup.config import AzureBlobTargetConfig, validate_dataset_name
from perfectly_good_fuseki.backup.manifest import (
    MANIFEST_SUFFIX,
    BackupManifest,
    ManifestError,
    sanitize_object_key,
)
from perfectly_good_fuseki.backup.targets import BackupEntry, PutObjectMetadata, TargetError

_STORAGE_CLASS_TO_AZURE_TIER: dict[str, str] = {
    "STANDARD": "Hot",
    "HOT": "Hot",
    "STANDARD_IA": "Cool",
    "ONEZONE_IA": "Cool",
    "COOL": "Cool",
    "GLACIER_IR": "Cold",
    "COLD": "Cold",
    "GLACIER": "Archive",
    "DEEP_ARCHIVE": "Archive",
    "ARCHIVE": "Archive",
}


def resolve_azure_access_tier(storage_class: str, *, override: str | None = None) -> str | None:
    """Map a generic/AWS storage class or explicit Azure tier override to an Azure Blob access tier."""
    if override is not None:
        return override
    return _STORAGE_CLASS_TO_AZURE_TIER.get(storage_class.strip().upper())


def _build_azure_tags_and_metadata(metadata: PutObjectMetadata) -> dict[str, str]:
    """Build deterministic key/value map used for both Azure Blob Metadata and Blob Index Tags."""
    result: dict[str, str] = {
        "tier": metadata.tier,
        "dataset": metadata.dataset,
    }
    for key in sorted(metadata.extra_tags):
        if key in {"tier", "dataset"}:
            continue
        result[key] = metadata.extra_tags[key]
    return result


def _format_azure_error(operation: str, container: str, key: str | None, exc: Exception) -> str:
    """Format an Azure SDK error concisely without leaking account keys or SAS tokens."""
    target_desc = f"azure://{container}/{key}" if key else f"azure://{container}"
    status = getattr(exc, "status_code", None)
    error_code = getattr(exc, "error_code", None)
    parts: list[str] = []
    if status is not None:
        parts.append(f"HTTP {status}")
    if error_code:
        parts.append(str(error_code))
    prefix = f"{' '.join(parts)}: " if parts else ""
    msg = getattr(exc, "reason", None) or str(exc).splitlines()[0]
    return f"Azure {operation} failed for {target_desc}: {prefix}{msg}"


def _build_container_client(cfg: AzureBlobTargetConfig) -> Any:
    """Lazily import `azure-storage-blob` and construct a configured `ContainerClient`."""
    try:
        from azure.storage.blob import BlobServiceClient
    except ImportError as exc:
        raise TargetError(
            "Azure Blob backup target requires 'azure-storage-blob' "
            "(install with: pip install 'perfectly-good-fuseki[azure]' or `uv sync --group dev`)"
        ) from exc

    client_kwargs: dict[str, Any] = {}
    if not cfg.verify_tls:
        client_kwargs["connection_verify"] = False
    elif cfg.ca_bundle is not None:
        client_kwargs["connection_verify"] = str(cfg.ca_bundle)

    if cfg.connection_string is not None:
        conn_str = cfg.connection_string.resolve().get_secret_value()
        service_client = BlobServiceClient.from_connection_string(conn_str, **client_kwargs)
        return service_client.get_container_client(cfg.container)

    account_url = cfg.account_url or f"https://{cfg.account_name}.blob.core.windows.net"
    credential: Any
    if cfg.account_key is not None:
        credential = cfg.account_key.resolve().get_secret_value()
    elif cfg.sas_token is not None:
        credential = cfg.sas_token.resolve().get_secret_value().lstrip("?")
    else:
        try:
            az_identity = importlib.import_module("azure.identity")
        except ImportError as exc:
            raise TargetError(
                "Azure Managed/Workload Identity requires 'azure-identity' when no account_key, "
                "sas_token, or connection_string is configured"
            ) from exc
        credential = az_identity.DefaultAzureCredential()
    service_client = BlobServiceClient(account_url=account_url, credential=credential, **client_kwargs)
    return service_client.get_container_client(cfg.container)


def _make_content_settings(content_type: str) -> Any:
    try:
        from azure.storage.blob import ContentSettings
    except ImportError:
        return {"content_type": content_type}
    return ContentSettings(content_type=content_type)


def _make_standard_blob_tier(tier: str) -> Any:
    try:
        from azure.storage.blob import StandardBlobTier
    except ImportError:
        return tier
    return StandardBlobTier(tier)


def _make_immutability_policy(metadata: PutObjectMetadata) -> Any | None:
    if metadata.lock_mode == "NONE":
        return None
    if metadata.retain_until is None:
        raise TargetError(
            f"Azure Blob immutability mode {metadata.lock_mode!r} requires a non-null retain_until timestamp"
        )
    if metadata.retain_until.tzinfo is None:
        raise TargetError("Azure Blob immutability retain_until timestamp must be timezone-aware")
    policy_mode = "Locked" if metadata.lock_mode == "COMPLIANCE" else "Unlocked"
    expiry_utc = metadata.retain_until.astimezone(UTC)
    try:
        from azure.storage.blob import ImmutabilityPolicy
    except ImportError:
        return {"expiry_time": expiry_utc, "policy_mode": policy_mode}
    return ImmutabilityPolicy(expiry_time=expiry_utc, policy_mode=policy_mode)


class AzureBlobBackupTarget:
    """Streaming Azure Blob Storage / ADLS Gen2 backup target with WORM immutability, tags, and access tiers.

    The backup write path (`put_stream` / `put_bytes`) is strictly append-only (`overwrite=False` /
    `if_none_match="*"`) and never calls `delete_blob`, `download_blob`, `get_blob_properties`, or `list_blobs`.
    """

    def __init__(self, config: AzureBlobTargetConfig, *, container_client: Any | None = None) -> None:
        self._config = config
        self._container_client: Any = (
            container_client if container_client is not None else _build_container_client(config)
        )
        self._block_size = config.block_size_mb * 1024 * 1024

    @property
    def target_type(self) -> str:
        return "azure-blob"

    @property
    def container(self) -> str:
        return self._config.container

    @property
    def prefix(self) -> str:
        return self._config.prefix

    @property
    def config(self) -> AzureBlobTargetConfig:
        return self._config

    def _build_commit_kwargs(self, metadata: PutObjectMetadata) -> dict[str, Any]:
        kv = _build_azure_tags_and_metadata(metadata)
        kwargs: dict[str, Any] = {
            "content_settings": _make_content_settings(metadata.content_type),
            "metadata": kv,
            "tags": kv,
        }
        access_tier = resolve_azure_access_tier(metadata.storage_class, override=self._config.access_tier)
        if access_tier is not None:
            kwargs["standard_blob_tier"] = _make_standard_blob_tier(access_tier)
        if self._config.encryption_scope is not None:
            kwargs["encryption_scope"] = self._config.encryption_scope
        immutability = _make_immutability_policy(metadata)
        if immutability is not None:
            kwargs["immutability_policy"] = immutability
        return kwargs

    def _upload_single(self, safe_key: str, data: bytes, metadata: PutObjectMetadata) -> int:
        kwargs = self._build_commit_kwargs(metadata)
        blob_client = self._container_client.get_blob_client(safe_key)
        try:
            blob_client.upload_blob(data, overwrite=False, **kwargs)
        except TargetError:
            raise
        except Exception as exc:
            raise TargetError(_format_azure_error("UploadBlob", self._config.container, safe_key, exc)) from exc
        return len(data)

    def _stage_block(
        self,
        blob_client: Any,
        safe_key: str,
        upload_token: str,
        block_num: int,
        block_bytes: bytes,
    ) -> str:
        # Azure requires all Block IDs in a blob to be base64-encoded strings of identical length.
        # Include a per-upload random token so retried/overlapping uploads never clobber uncommitted blocks.
        block_id = base64.b64encode(f"pgf-{upload_token}-{block_num:08d}".encode("ascii")).decode("ascii")
        stage_kwargs: dict[str, Any] = {}
        if self._config.encryption_scope is not None:
            stage_kwargs["encryption_scope"] = self._config.encryption_scope
        try:
            blob_client.stage_block(block_id=block_id, data=block_bytes, **stage_kwargs)
        except Exception as exc:
            raise TargetError(
                _format_azure_error(f"StageBlock #{block_num}", self._config.container, safe_key, exc)
            ) from exc
        return block_id

    def put_stream(self, key: str, chunks: Iterable[bytes], metadata: PutObjectMetadata) -> int:
        safe_key = sanitize_object_key(key)
        upload_token = uuid.uuid4().hex[:8]
        buf = bytearray()
        blob_client: Any | None = None
        block_ids: list[str] = []
        total = 0

        for chunk in chunks:
            if not chunk:
                continue
            buf.extend(chunk)
            while len(buf) > self._block_size:
                block_bytes = bytes(buf[: self._block_size])
                del buf[: self._block_size]
                if blob_client is None:
                    blob_client = self._container_client.get_blob_client(safe_key)
                block_ids.append(
                    self._stage_block(blob_client, safe_key, upload_token, len(block_ids) + 1, block_bytes)
                )
                total += len(block_bytes)

        if blob_client is None:
            return self._upload_single(safe_key, bytes(buf), metadata)

        if buf:
            tail = bytes(buf)
            block_ids.append(self._stage_block(blob_client, safe_key, upload_token, len(block_ids) + 1, tail))
            total += len(tail)

        commit_kwargs = self._build_commit_kwargs(metadata)
        try:
            # if_none_match="*" guarantees strictly append-only creation (never overwrites existing backups).
            blob_client.commit_block_list(block_ids, if_none_match="*", **commit_kwargs)
        except Exception as exc:
            raise TargetError(_format_azure_error("CommitBlockList", self._config.container, safe_key, exc)) from exc
        return total

    def put_bytes(self, key: str, data: bytes, metadata: PutObjectMetadata) -> int:
        safe_key = sanitize_object_key(key)
        if len(data) <= self._block_size:
            return self._upload_single(safe_key, data, metadata)
        return self.put_stream(safe_key, (data,), metadata)

    def get_stream(self, key: str, *, chunk_size: int = 65536) -> Iterator[bytes]:
        _ = chunk_size  # Azure SDK StorageStreamDownloader streams in internal chunk sizes via `.chunks()`.
        safe_key = sanitize_object_key(key)
        blob_client = self._container_client.get_blob_client(safe_key)
        try:
            downloader = blob_client.download_blob(max_concurrency=1)
        except Exception as exc:
            raise TargetError(_format_azure_error("DownloadBlob", self._config.container, safe_key, exc)) from exc

        try:
            for chunk in downloader.chunks():
                if chunk:
                    yield bytes(chunk)
        except Exception as exc:
            raise TargetError(
                _format_azure_error("DownloadBlob stream", self._config.container, safe_key, exc)
            ) from exc
        finally:
            if hasattr(downloader, "close"):
                with contextlib.suppress(Exception):
                    downloader.close()

    def get_bytes(self, key: str) -> bytes:
        return b"".join(self.get_stream(key))

    def list_manifests(self, *, dataset: str | None = None) -> list[BackupEntry]:
        filter_ds = validate_dataset_name(dataset) if dataset is not None else None
        prefix_parts = [part for part in (self._config.prefix, filter_ds) if part]
        list_prefix = f"{'/'.join(prefix_parts)}/" if prefix_parts else None

        try:
            blobs = self._container_client.list_blobs(name_starts_with=list_prefix)
            manifest_keys = [
                str(blob.name if hasattr(blob, "name") else blob["name"])
                for blob in blobs
                if str(blob.name if hasattr(blob, "name") else blob["name"]).endswith(MANIFEST_SUFFIX)
            ]
        except Exception as exc:
            raise TargetError(_format_azure_error("ListBlobs", self._config.container, list_prefix, exc)) from exc

        entries: list[BackupEntry] = []
        for manifest_key in manifest_keys:
            fallback_payload = manifest_key[: -len(MANIFEST_SUFFIX)]
            try:
                raw = self.get_bytes(manifest_key)
                manifest = BackupManifest.from_json_bytes(raw, fallback_payload_key=fallback_payload)
            except (TargetError, ManifestError) as exc:
                raise TargetError(f"failed to load manifest {manifest_key!r}: {exc}") from exc
            if filter_ds is not None and manifest.dataset != filter_ds:
                continue
            payload_key = manifest.payload_key or fallback_payload
            entries.append(BackupEntry(manifest_key=manifest_key, payload_key=payload_key, manifest=manifest))

        entries.sort(key=lambda e: (e.manifest.created_at_dt, e.manifest_key), reverse=True)
        return entries
