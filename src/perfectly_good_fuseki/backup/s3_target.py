"""Write-only-safe AWS S3 (and S3-compatible) `BackupTarget` implementation with Object Lock WORM."""

import contextlib
import urllib.parse
from collections.abc import Iterable, Iterator
from datetime import UTC
from typing import Any

from perfectly_good_fuseki.backup.config import S3TargetConfig, validate_dataset_name
from perfectly_good_fuseki.backup.manifest import (
    MANIFEST_SUFFIX,
    BackupManifest,
    ManifestError,
    sanitize_object_key,
)
from perfectly_good_fuseki.backup.targets import BackupEntry, PutObjectMetadata, TargetError


def _encode_s3_tags(metadata: PutObjectMetadata) -> str:
    """Encode object tags as a deterministic URL query string with `tier` and `dataset`."""
    tags: list[tuple[str, str]] = [
        ("tier", metadata.tier),
        ("dataset", metadata.dataset),
    ]
    for key in sorted(metadata.extra_tags):
        if key in {"tier", "dataset"}:
            continue
        tags.append((key, metadata.extra_tags[key]))
    return urllib.parse.urlencode(tags)


def _format_s3_error(operation: str, bucket: str, key: str | None, exc: Exception) -> str:
    """Format an S3 client error concisely without exposing credentials."""
    target_desc = f"s3://{bucket}/{key}" if key else f"s3://{bucket}"
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error") or {}
        meta = response.get("ResponseMetadata") or {}
        code = err.get("Code", "UnknownError")
        msg = err.get("Message", str(exc))
        status = meta.get("HTTPStatusCode")
        status_part = f"HTTP {status} " if status else ""
        return f"S3 {operation} failed for {target_desc}: {status_part}{code}: {msg}"
    return f"S3 {operation} failed for {target_desc}: {exc}"


def _build_s3_client(cfg: S3TargetConfig) -> Any:
    """Lazily import `boto3` and construct a configured S3 client."""
    try:
        import boto3
        from botocore.config import Config as BotocoreConfig
    except ImportError as exc:
        raise TargetError(
            "S3 backup target requires 'boto3' (install with: pip install 'perfectly-good-fuseki[s3]' "
            "or `uv sync --group dev`)"
        ) from exc

    boto_cfg = BotocoreConfig(
        signature_version="s3v4",
        s3={"addressing_style": cfg.addressing_style},
        retries={"max_attempts": 3, "mode": "standard"},
    )
    client_kwargs: dict[str, Any] = {
        "region_name": cfg.region,
        "config": boto_cfg,
    }
    if cfg.endpoint_url is not None:
        client_kwargs["endpoint_url"] = cfg.endpoint_url
    if not cfg.verify_tls:
        client_kwargs["verify"] = False
    elif cfg.ca_bundle is not None:
        client_kwargs["verify"] = str(cfg.ca_bundle)

    if cfg.access_key_id is not None and cfg.secret_access_key is not None:
        client_kwargs["aws_access_key_id"] = cfg.access_key_id.resolve().get_secret_value()
        client_kwargs["aws_secret_access_key"] = cfg.secret_access_key.resolve().get_secret_value()
        if cfg.session_token is not None:
            client_kwargs["aws_session_token"] = cfg.session_token.resolve().get_secret_value()

    return boto3.client("s3", **client_kwargs)


class S3BackupTarget:
    """Streaming AWS S3 / S3-compatible backup target supporting GFS tagging, SSE, and Object Lock WORM.

    The backup write path (`put_stream` / `put_bytes`) is strictly append-only and never calls
    `DeleteObject`, `GetObject`, `HeadObject`, or `ListObjectsV2`.
    """

    def __init__(self, config: S3TargetConfig, *, client: Any | None = None) -> None:
        self._config = config
        self._client: Any = client if client is not None else _build_s3_client(config)
        self._part_size = config.multipart_chunk_size_mb * 1024 * 1024

    @property
    def target_type(self) -> str:
        return "s3"

    @property
    def bucket(self) -> str:
        return self._config.bucket

    @property
    def prefix(self) -> str:
        return self._config.prefix

    @property
    def config(self) -> S3TargetConfig:
        return self._config

    def _build_write_kwargs(self, safe_key: str, metadata: PutObjectMetadata) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "Bucket": self._config.bucket,
            "Key": safe_key,
            "ContentType": metadata.content_type,
            "StorageClass": metadata.storage_class,
            "Tagging": _encode_s3_tags(metadata),
        }
        if self._config.sse is not None:
            kwargs["ServerSideEncryption"] = self._config.sse
            if self._config.kms_key_id is not None:
                kwargs["SSEKMSKeyId"] = self._config.kms_key_id

        if metadata.lock_mode != "NONE":
            if metadata.retain_until is None:
                raise TargetError(
                    f"S3 Object Lock mode {metadata.lock_mode!r} requires a non-null retain_until timestamp"
                )
            if metadata.retain_until.tzinfo is None:
                raise TargetError("S3 Object Lock retain_until timestamp must be timezone-aware")
            kwargs["ObjectLockMode"] = metadata.lock_mode
            kwargs["ObjectLockRetainUntilDate"] = metadata.retain_until.astimezone(UTC)

        return kwargs

    def _put_single(self, safe_key: str, data: bytes, metadata: PutObjectMetadata) -> int:
        kwargs = self._build_write_kwargs(safe_key, metadata)
        kwargs["Body"] = data
        kwargs["IfNoneMatch"] = "*"
        try:
            self._client.put_object(**kwargs)
        except TargetError:
            raise
        except Exception as exc:
            raise TargetError(_format_s3_error("PutObject", self._config.bucket, safe_key, exc)) from exc
        return len(data)

    def _initiate_multipart(self, safe_key: str, metadata: PutObjectMetadata) -> str:
        kwargs = self._build_write_kwargs(safe_key, metadata)
        try:
            resp = self._client.create_multipart_upload(**kwargs)
        except TargetError:
            raise
        except Exception as exc:
            raise TargetError(_format_s3_error("CreateMultipartUpload", self._config.bucket, safe_key, exc)) from exc
        upload_id = resp.get("UploadId") if isinstance(resp, dict) else None
        if not isinstance(upload_id, str) or not upload_id:
            raise TargetError(
                f"S3 CreateMultipartUpload returned no UploadId for s3://{self._config.bucket}/{safe_key}"
            )
        return upload_id

    def _upload_part(self, safe_key: str, upload_id: str, part_number: int, part_bytes: bytes) -> dict[str, Any]:
        try:
            resp = self._client.upload_part(
                Bucket=self._config.bucket,
                Key=safe_key,
                UploadId=upload_id,
                PartNumber=part_number,
                Body=part_bytes,
            )
        except Exception as exc:
            raise TargetError(
                _format_s3_error(f"UploadPart #{part_number}", self._config.bucket, safe_key, exc)
            ) from exc
        etag = resp.get("ETag") if isinstance(resp, dict) else None
        if not isinstance(etag, str) or not etag:
            raise TargetError(
                f"S3 UploadPart #{part_number} returned no ETag for s3://{self._config.bucket}/{safe_key}"
            )
        return {"ETag": etag, "PartNumber": part_number}

    def put_stream(self, key: str, chunks: Iterable[bytes], metadata: PutObjectMetadata) -> int:
        safe_key = sanitize_object_key(key)
        buf = bytearray()
        upload_id: str | None = None
        parts: list[dict[str, Any]] = []
        total = 0

        try:
            for chunk in chunks:
                if not chunk:
                    continue
                buf.extend(chunk)
                while len(buf) > self._part_size:
                    part_bytes = bytes(buf[: self._part_size])
                    del buf[: self._part_size]
                    if upload_id is None:
                        upload_id = self._initiate_multipart(safe_key, metadata)
                    parts.append(self._upload_part(safe_key, upload_id, len(parts) + 1, part_bytes))
                    total += len(part_bytes)

            if upload_id is None:
                return self._put_single(safe_key, bytes(buf), metadata)

            if buf:
                tail = bytes(buf)
                parts.append(self._upload_part(safe_key, upload_id, len(parts) + 1, tail))
                total += len(tail)

            try:
                complete_resp = self._client.complete_multipart_upload(
                    Bucket=self._config.bucket,
                    Key=safe_key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                    IfNoneMatch="*",
                )
            except Exception as exc:
                raise TargetError(
                    _format_s3_error("CompleteMultipartUpload", self._config.bucket, safe_key, exc)
                ) from exc
            upload_id = None

            # Explicitly apply PutObjectRetention after multipart completion so S3-compatible servers
            # (including Moto) that do not propagate CreateMultipartUpload lock headers still enforce WORM.
            if metadata.lock_mode != "NONE":
                if metadata.retain_until is None or metadata.retain_until.tzinfo is None:
                    raise TargetError(
                        f"S3 Object Lock mode {metadata.lock_mode!r} requires a timezone-aware retain_until timestamp"
                    )
                ret_kwargs: dict[str, Any] = {
                    "Bucket": self._config.bucket,
                    "Key": safe_key,
                    "Retention": {
                        "Mode": metadata.lock_mode,
                        "RetainUntilDate": metadata.retain_until.astimezone(UTC),
                    },
                }
                version_id = complete_resp.get("VersionId") if isinstance(complete_resp, dict) else None
                if isinstance(version_id, str) and version_id:
                    ret_kwargs["VersionId"] = version_id
                try:
                    self._client.put_object_retention(**ret_kwargs)
                except Exception as exc:
                    raise TargetError(
                        _format_s3_error("PutObjectRetention", self._config.bucket, safe_key, exc)
                    ) from exc
            return total
        except Exception:
            if upload_id is not None:
                # Best-effort cleanup; write-only IAM roles without AbortMultipartUpload rely on bucket lifecycle rules.
                with contextlib.suppress(Exception):
                    self._client.abort_multipart_upload(
                        Bucket=self._config.bucket,
                        Key=safe_key,
                        UploadId=upload_id,
                    )
            raise

    def put_bytes(self, key: str, data: bytes, metadata: PutObjectMetadata) -> int:
        safe_key = sanitize_object_key(key)
        if len(data) <= self._part_size:
            return self._put_single(safe_key, data, metadata)
        return self.put_stream(safe_key, (data,), metadata)

    def get_stream(self, key: str, *, chunk_size: int = 65536) -> Iterator[bytes]:
        safe_key = sanitize_object_key(key)
        try:
            resp = self._client.get_object(Bucket=self._config.bucket, Key=safe_key)
        except Exception as exc:
            raise TargetError(_format_s3_error("GetObject", self._config.bucket, safe_key, exc)) from exc

        body = resp.get("Body") if isinstance(resp, dict) else None
        if body is None:
            raise TargetError(f"S3 GetObject returned no Body for s3://{self._config.bucket}/{safe_key}")

        try:
            if hasattr(body, "iter_chunks"):
                for chunk in body.iter_chunks(chunk_size=chunk_size):
                    if chunk:
                        yield bytes(chunk)
            else:
                while True:
                    chunk = body.read(chunk_size)
                    if not chunk:
                        break
                    yield bytes(chunk)
        except Exception as exc:
            raise TargetError(_format_s3_error("GetObject stream", self._config.bucket, safe_key, exc)) from exc
        finally:
            if hasattr(body, "close"):
                with contextlib.suppress(Exception):
                    body.close()

    def get_bytes(self, key: str) -> bytes:
        return b"".join(self.get_stream(key))

    def list_manifests(self, *, dataset: str | None = None) -> list[BackupEntry]:
        filter_ds = validate_dataset_name(dataset) if dataset is not None else None
        prefix_parts = [part for part in (self._config.prefix, filter_ds) if part]
        list_prefix = f"{'/'.join(prefix_parts)}/" if prefix_parts else ""

        manifest_keys: list[str] = []
        continuation: str | None = None
        while True:
            list_kwargs: dict[str, Any] = {"Bucket": self._config.bucket}
            if list_prefix:
                list_kwargs["Prefix"] = list_prefix
            if continuation is not None:
                list_kwargs["ContinuationToken"] = continuation
            try:
                resp = self._client.list_objects_v2(**list_kwargs)
            except Exception as exc:
                raise TargetError(
                    _format_s3_error("ListObjectsV2", self._config.bucket, list_prefix or None, exc)
                ) from exc

            for obj in resp.get("Contents") or ():
                obj_key = obj.get("Key")
                if isinstance(obj_key, str) and obj_key.endswith(MANIFEST_SUFFIX):
                    manifest_keys.append(obj_key)

            if resp.get("IsTruncated") and resp.get("NextContinuationToken"):
                continuation = str(resp["NextContinuationToken"])
            else:
                break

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
