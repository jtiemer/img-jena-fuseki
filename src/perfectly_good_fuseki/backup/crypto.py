"""Pluggable in-flight client-side streaming AEAD encryption (`x25519` hybrid & `aws-kms` envelope) (#143)."""

import base64
import os
import struct
from typing import Any

from perfectly_good_fuseki.backup.config import PipelineConfig
from perfectly_good_fuseki.backup.manifest import BackupManifest

STREAM_MAGIC = b"PGFENC01"
STREAM_CHUNK_SIZE = 65536
MAX_STREAM_CHUNK_SIZE = 16 * 1024 * 1024  # 16 MiB hard safety ceiling per AEAD frame
_GCM_TAG_LEN = 16
_LEN_STRUCT = struct.Struct(">I")
_NONCE_STRUCT = struct.Struct(">QI")
_AAD_STRUCT = struct.Struct(">8sQB")


class CryptoError(RuntimeError):
    """Raised when client-side encryption, decryption, or key unwrapping fails."""


def _import_cryptography() -> tuple[Any, Any, Any, Any, Any]:
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise CryptoError(
            "Client-side AEAD encryption requires 'cryptography' "
            "(install with: pip install 'perfectly-good-fuseki[crypto]' or `uv sync --group dev`)"
        ) from exc
    return AESGCM, HKDF, (hashes, serialization), (X25519PrivateKey, X25519PublicKey), InvalidTag


def generate_x25519_keypair() -> tuple[str, str]:
    """Generate a base64-encoded `(public_key_b64, private_key_b64)` X25519 keypair."""
    _, _, (_, serialization), (X25519PrivateKey, _), _ = _import_cryptography()
    priv = X25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return base64.b64encode(pub_raw).decode("ascii"), base64.b64encode(priv_raw).decode("ascii")


def _load_x25519_public_key(raw_key: str) -> Any:
    _, _, (_, serialization), (_, X25519PublicKey), _ = _import_cryptography()
    text = raw_key.strip()
    if text.startswith("-----BEGIN"):
        return serialization.load_pem_public_key(text.encode("utf-8"))
    try:
        decoded = base64.b64decode(text, validate=True)
        return X25519PublicKey.from_public_bytes(decoded)
    except Exception as exc:
        raise CryptoError(f"invalid X25519 public key: {exc}") from exc


def _load_x25519_private_key(raw_key: str) -> Any:
    _, _, (_, serialization), (X25519PrivateKey, _), _ = _import_cryptography()
    text = raw_key.strip()
    if text.startswith("-----BEGIN"):
        return serialization.load_pem_private_key(text.encode("utf-8"), password=None)
    try:
        decoded = base64.b64decode(text, validate=True)
        return X25519PrivateKey.from_private_bytes(decoded)
    except Exception as exc:
        raise CryptoError(f"invalid X25519 private key: {exc}") from exc


def _derive_x25519_kek(shared_secret: bytes, eph_pub_raw: bytes) -> bytes:
    _, HKDF, (hashes, _), _, _ = _import_cryptography()
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=eph_pub_raw,
        info=b"pgfuseki-x25519-aead-v1",
    )
    return hkdf.derive(shared_secret)


def _build_kms_client(pipeline: PipelineConfig) -> Any:
    try:
        import boto3
        from botocore.config import Config as BotocoreConfig
    except ImportError as exc:
        raise CryptoError(
            "AWS KMS encryption requires 'boto3' (install with: pip install 'perfectly-good-fuseki[s3]' "
            "or `uv sync --group dev`)"
        ) from exc

    kwargs: dict[str, Any] = {
        "region_name": pipeline.kms_region,
        "config": BotocoreConfig(retries={"max_attempts": 3, "mode": "standard"}),
    }
    if pipeline.kms_endpoint_url is not None:
        kwargs["endpoint_url"] = pipeline.kms_endpoint_url
    if pipeline.kms_access_key_id is not None and pipeline.kms_secret_access_key is not None:
        kwargs["aws_access_key_id"] = pipeline.kms_access_key_id.resolve().get_secret_value()
        kwargs["aws_secret_access_key"] = pipeline.kms_secret_access_key.resolve().get_secret_value()
    return boto3.client("kms", **kwargs)


class ChunkedAeadEncryptor:
    """Bounded-memory chunked AES-256-GCM streaming encryptor with per-chunk counter + final-chunk AAD."""

    def __init__(self, dek: bytes, *, chunk_size: int = STREAM_CHUNK_SIZE) -> None:
        if len(dek) != 32:
            raise CryptoError(f"AES-256-GCM DEK must be 32 bytes (got {len(dek)})")
        AESGCM, _, _, _, _ = _import_cryptography()
        self._aesgcm = AESGCM(dek)
        self._chunk_size = chunk_size
        self._buf = bytearray()
        self._counter = 0
        self._header_emitted = False

    def _encrypt_chunk(self, plaintext: bytes, *, is_final: bool) -> bytes:
        flag = 1 if is_final else 0
        nonce = _NONCE_STRUCT.pack(self._counter, flag)
        aad = _AAD_STRUCT.pack(STREAM_MAGIC, self._counter, flag)
        ct = self._aesgcm.encrypt(nonce, plaintext, aad)
        self._counter += 1
        return _LEN_STRUCT.pack(len(ct)) + ct

    def update(self, data: bytes) -> bytes:
        out = bytearray()
        if not self._header_emitted:
            out.extend(STREAM_MAGIC)
            self._header_emitted = True
        if data:
            self._buf.extend(data)
        while len(self._buf) > self._chunk_size:
            chunk = bytes(self._buf[: self._chunk_size])
            del self._buf[: self._chunk_size]
            out.extend(self._encrypt_chunk(chunk, is_final=False))
        return bytes(out)

    def finalize(self) -> bytes:
        out = bytearray()
        if not self._header_emitted:
            out.extend(STREAM_MAGIC)
            self._header_emitted = True
        tail = bytes(self._buf)
        self._buf.clear()
        out.extend(self._encrypt_chunk(tail, is_final=True))
        return bytes(out)


class ChunkedAeadDecryptor:
    """Bounded-memory chunked AES-256-GCM streaming decryptor rejecting tamper, reorder, and truncation."""

    def __init__(self, dek: bytes, *, max_chunk_size: int = STREAM_CHUNK_SIZE) -> None:
        if len(dek) != 32:
            raise CryptoError(f"AES-256-GCM DEK must be 32 bytes (got {len(dek)})")
        if isinstance(max_chunk_size, bool) or not isinstance(max_chunk_size, int):
            raise CryptoError(f"invalid max_chunk_size: {max_chunk_size!r}")
        if not (1 <= max_chunk_size <= MAX_STREAM_CHUNK_SIZE):
            raise CryptoError(
                f"invalid encrypted stream chunk_size {max_chunk_size} (expected 1..{MAX_STREAM_CHUNK_SIZE})"
            )
        AESGCM, _, _, _, InvalidTag = _import_cryptography()
        self._aesgcm = AESGCM(dek)
        self._invalid_tag = InvalidTag
        self._max_frame_len = max_chunk_size + _GCM_TAG_LEN
        self._buf = bytearray()
        self._counter = 0
        self._header_parsed = False
        self._finished = False

    def _validate_frame_len(self, frame_len: int) -> None:
        if frame_len < _GCM_TAG_LEN or frame_len > self._max_frame_len:
            raise CryptoError(
                f"invalid encrypted backup frame length {frame_len} (expected {_GCM_TAG_LEN}..{self._max_frame_len})"
            )

    def _decrypt_frame(self, ct: bytes, *, is_final: bool) -> bytes:
        flag = 1 if is_final else 0
        nonce = _NONCE_STRUCT.pack(self._counter, flag)
        aad = _AAD_STRUCT.pack(STREAM_MAGIC, self._counter, flag)
        pt = self._aesgcm.decrypt(nonce, ct, aad)
        self._counter += 1
        return pt

    def update(self, data: bytes) -> bytes:
        if data:
            self._buf.extend(data)
        out = bytearray()
        if not self._header_parsed:
            if len(self._buf) < len(STREAM_MAGIC):
                return b""
            magic = bytes(self._buf[: len(STREAM_MAGIC)])
            if magic != STREAM_MAGIC:
                raise CryptoError(f"invalid encrypted backup stream header: {magic!r}")
            del self._buf[: len(STREAM_MAGIC)]
            self._header_parsed = True

        # Keep at least one complete frame buffered until finalize() so we know which frame is final.
        while True:
            if len(self._buf) < _LEN_STRUCT.size:
                break
            frame_len = _LEN_STRUCT.unpack_from(self._buf, 0)[0]
            self._validate_frame_len(frame_len)
            total_needed = _LEN_STRUCT.size + frame_len
            # Only decrypt as intermediate when we already have at least 1 byte of the NEXT frame.
            if len(self._buf) <= total_needed:
                break
            ct = bytes(self._buf[_LEN_STRUCT.size : total_needed])
            del self._buf[:total_needed]
            try:
                out.extend(self._decrypt_frame(ct, is_final=False))
            except self._invalid_tag as exc:
                raise CryptoError(
                    f"AEAD authentication failed on chunk #{self._counter} (ciphertext tampered or wrong key)"
                ) from exc
        return bytes(out)

    def finalize(self) -> bytes:
        if not self._header_parsed:
            raise CryptoError("truncated encrypted backup stream (missing header)")
        if len(self._buf) < _LEN_STRUCT.size:
            raise CryptoError("truncated encrypted backup stream (missing final chunk length)")
        frame_len = _LEN_STRUCT.unpack_from(self._buf, 0)[0]
        self._validate_frame_len(frame_len)
        total_needed = _LEN_STRUCT.size + frame_len
        if len(self._buf) != total_needed:
            raise CryptoError("truncated or corrupted encrypted backup stream (frame length mismatch)")
        ct = bytes(self._buf[_LEN_STRUCT.size : total_needed])
        self._buf.clear()
        try:
            pt = self._decrypt_frame(ct, is_final=True)
        except self._invalid_tag as exc:
            raise CryptoError(
                f"AEAD authentication failed on final chunk #{self._counter} "
                "(ciphertext tampered, truncated, or wrong key)"
            ) from exc
        self._finished = True
        return pt


def create_encryption_session(
    pipeline: PipelineConfig,
    *,
    kms_client: Any | None = None,
) -> tuple[ChunkedAeadEncryptor, dict[str, Any]]:
    """Create a write-only streaming encryptor and manifest `encryption_metadata` dict."""
    if pipeline.encryption == "x25519":
        if not pipeline.x25519_public_key:
            raise CryptoError("pipeline.x25519_public_key is required for encryption='x25519'")
        AESGCM, _, (_, serialization), (X25519PrivateKey, _), _ = _import_cryptography()
        recipient_pub = _load_x25519_public_key(pipeline.x25519_public_key)
        eph_priv = X25519PrivateKey.generate()
        eph_pub_raw = eph_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        shared = eph_priv.exchange(recipient_pub)
        kek = _derive_x25519_kek(shared, eph_pub_raw)
        dek = os.urandom(32)
        wrapped_dek = AESGCM(kek).encrypt(b"\x00" * 12, dek, eph_pub_raw)
        meta = {
            "algorithm": "X25519-HKDF-SHA256-AES-256-GCM-STREAM",
            "chunk_size": STREAM_CHUNK_SIZE,
            "ephemeral_public_key_b64": base64.b64encode(eph_pub_raw).decode("ascii"),
            "wrapped_dek_b64": base64.b64encode(wrapped_dek).decode("ascii"),
        }
        return ChunkedAeadEncryptor(dek, chunk_size=STREAM_CHUNK_SIZE), meta

    if pipeline.encryption == "aws-kms":
        if not pipeline.kms_key_id:
            raise CryptoError("pipeline.kms_key_id is required for encryption='aws-kms'")
        client = kms_client if kms_client is not None else _build_kms_client(pipeline)
        try:
            resp = client.generate_data_key(KeyId=pipeline.kms_key_id, KeySpec="AES_256")
        except Exception as exc:
            raise CryptoError(f"AWS KMS GenerateDataKey failed for {pipeline.kms_key_id!r}: {exc}") from exc
        dek = bytes(resp["Plaintext"])
        wrapped_dek = bytes(resp["CiphertextBlob"])
        resolved_key_id = str(resp.get("KeyId") or pipeline.kms_key_id)
        meta = {
            "algorithm": "AWS-KMS-AES-256-GCM-STREAM",
            "chunk_size": STREAM_CHUNK_SIZE,
            "kms_key_id": resolved_key_id,
            "wrapped_dek_b64": base64.b64encode(wrapped_dek).decode("ascii"),
        }
        return ChunkedAeadEncryptor(dek, chunk_size=STREAM_CHUNK_SIZE), meta

    raise CryptoError(f"unsupported encryption mode for session: {pipeline.encryption!r}")


def create_decryption_session(
    manifest: BackupManifest,
    pipeline: PipelineConfig,
    *,
    kms_client: Any | None = None,
) -> ChunkedAeadDecryptor:
    """Unwrap the backup DEK using restore credentials and return a streaming AEAD decryptor."""
    meta = manifest.encryption_metadata
    raw_chunk_size = meta.get("chunk_size", STREAM_CHUNK_SIZE)
    if isinstance(raw_chunk_size, bool) or not isinstance(raw_chunk_size, int):
        raise CryptoError(f"invalid chunk_size in manifest encryption_metadata: {raw_chunk_size!r}")
    if manifest.encryption == "x25519":
        if pipeline.x25519_private_key is None:
            raise CryptoError("pipeline.x25519_private_key is required to decrypt 'x25519' backups")
        AESGCM, _, _, _, InvalidTag = _import_cryptography()
        priv = _load_x25519_private_key(pipeline.x25519_private_key.resolve().get_secret_value())
        eph_pub_b64 = meta.get("ephemeral_public_key_b64")
        wrapped_b64 = meta.get("wrapped_dek_b64")
        if not isinstance(eph_pub_b64, str) or not isinstance(wrapped_b64, str):
            raise CryptoError("manifest encryption_metadata missing ephemeral_public_key_b64 or wrapped_dek_b64")
        eph_pub_raw = base64.b64decode(eph_pub_b64)
        wrapped_dek = base64.b64decode(wrapped_b64)
        eph_pub = _load_x25519_public_key(eph_pub_b64)
        shared = priv.exchange(eph_pub)
        kek = _derive_x25519_kek(shared, eph_pub_raw)
        try:
            dek = AESGCM(kek).decrypt(b"\x00" * 12, wrapped_dek, eph_pub_raw)
        except InvalidTag as exc:
            raise CryptoError("failed to unwrap X25519 DEK (wrong private key or tampered manifest)") from exc
        return ChunkedAeadDecryptor(dek, max_chunk_size=raw_chunk_size)

    if manifest.encryption == "aws-kms":
        wrapped_b64 = meta.get("wrapped_dek_b64")
        if not isinstance(wrapped_b64, str):
            raise CryptoError("manifest encryption_metadata missing wrapped_dek_b64")
        wrapped_dek = base64.b64decode(wrapped_b64)
        client = kms_client if kms_client is not None else _build_kms_client(pipeline)
        decrypt_kwargs: dict[str, Any] = {"CiphertextBlob": wrapped_dek}
        key_id = pipeline.kms_key_id or meta.get("kms_key_id")
        if isinstance(key_id, str) and key_id:
            decrypt_kwargs["KeyId"] = key_id
        try:
            resp = client.decrypt(**decrypt_kwargs)
        except Exception as exc:
            raise CryptoError(f"AWS KMS Decrypt failed: {exc}") from exc
        dek = bytes(resp["Plaintext"])
        return ChunkedAeadDecryptor(dek, max_chunk_size=raw_chunk_size)

    raise CryptoError(f"unsupported encryption mode for decryption: {manifest.encryption!r}")
