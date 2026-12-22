"""Offline unit tests for client-side streaming AEAD encryption (x25519 hybrid & aws-kms envelope) (#143)."""

import io
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from perfectly_good_fuseki.backup import (
    MANIFEST_SCHEMA_VERSION,
    BackupConfigError,
    BackupManifest,
    CryptoError,
    PipelineConfig,
    SecretRef,
    StreamingBackupEncoder,
    decode_and_verify_stream,
    generate_x25519_keypair,
    load_backup_config,
)
from perfectly_good_fuseki.backup.config import EncryptionKind
from perfectly_good_fuseki.backup.manifest import build_payload_key, format_utc_iso

SECRET_NQUADS = (
    b'<http://example.org/secret/entity> <http://www.w3.org/2000/01/rdf-schema#label> "top-secret-clinical-term" .\n'
    * 2000
)  # ~220 KiB -> spans multiple 64 KiB AEAD stream chunks!


class _FakeKmsClient:
    """In-memory KMS stub enforcing encrypt-only (`generate_data_key`) vs restore (`decrypt`) separation."""

    def __init__(self, *, allow_decrypt: bool = True) -> None:
        self.allow_decrypt = allow_decrypt
        self.calls: list[str] = []
        self._blobs: dict[bytes, bytes] = {}

    def generate_data_key(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("generate_data_key")
        dek = os.urandom(32)
        blob = b"KMS-WRAPPED:" + os.urandom(16)
        self._blobs[blob] = dek
        return {"KeyId": kwargs["KeyId"], "Plaintext": dek, "CiphertextBlob": blob}

    def decrypt(self, **kwargs: Any) -> dict[str, Any]:
        if not self.allow_decrypt:
            raise AssertionError("backup runner must NEVER call kms:Decrypt")
        self.calls.append("decrypt")
        blob = bytes(kwargs["CiphertextBlob"])
        if blob not in self._blobs:
            raise RuntimeError("InvalidCiphertextException")
        return {"KeyId": kwargs.get("KeyId", "arn:aws:kms:test"), "Plaintext": self._blobs[blob]}


def _make_manifest(
    *,
    encoder: StreamingBackupEncoder,
    encryption: EncryptionKind,
) -> BackupManifest:
    stats = encoder.stats
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    return BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        dataset="default",
        created_at=format_utc_iso(now),
        tier="daily",
        source_mode="http-stream",
        format="n-quads",
        compression="zstd",
        compression_level=3,
        encryption=encryption,
        plaintext_sha256=stats.plaintext_sha256,
        payload_sha256=stats.payload_sha256,
        plaintext_bytes=stats.plaintext_bytes,
        payload_bytes=stats.payload_bytes,
        quad_count=stats.quad_count,
        fuseki_version="6.4.0",
        retain_until=format_utc_iso(now),
        encryption_metadata=encoder.encryption_metadata,
    )


def test_x25519_streaming_aead_roundtrip_tamper_truncation_and_wrong_key() -> None:
    pub_b64, priv_b64 = generate_x25519_keypair()
    _, wrong_priv_b64 = generate_x25519_keypair()

    # Backup runner ONLY has the public key (zero private key!).
    enc_pipe = PipelineConfig(compression="zstd", compression_level=3, encryption="x25519", x25519_public_key=pub_b64)
    encoder = StreamingBackupEncoder(enc_pipe)
    ciphertext = b"".join(encoder.encode([SECRET_NQUADS[i : i + 10000] for i in range(0, len(SECRET_NQUADS), 10000)]))

    # Ciphertext must contain zero plaintext RDF strings.
    assert b"top-secret-clinical-term" not in ciphertext
    assert b"example.org/secret" not in ciphertext
    assert encoder.encryption_metadata["algorithm"] == "X25519-HKDF-SHA256-AES-256-GCM-STREAM"

    manifest = _make_manifest(encoder=encoder, encryption="x25519")
    # Manifest round-trips cleanly through JSON preserving encryption_metadata.
    reloaded = BackupManifest.from_json_bytes(manifest.to_json_bytes())
    assert reloaded.encryption == "x25519"
    assert reloaded.encryption_metadata == manifest.encryption_metadata

    # Restore with correct private key succeeds with exact plaintext match.
    dec_pipe = PipelineConfig(
        compression="zstd",
        encryption="x25519",
        x25519_private_key=SecretRef("direct", priv_b64),
    )
    out = io.BytesIO()
    stats = decode_and_verify_stream([ciphertext], reloaded, sink=out, pipeline=dec_pipe)
    assert out.getvalue() == SECRET_NQUADS
    assert stats.plaintext_bytes == len(SECRET_NQUADS)

    # Wrong private key fails closed on DEK unwrap.
    wrong_pipe = PipelineConfig(
        compression="zstd",
        encryption="x25519",
        x25519_private_key=SecretRef("direct", wrong_priv_b64),
    )
    with pytest.raises(CryptoError, match="failed to unwrap X25519 DEK"):
        decode_and_verify_stream([ciphertext], reloaded, pipeline=wrong_pipe)

    # Single-bit tamper fails AEAD authentication.
    tampered = bytearray(ciphertext)
    tampered[20] ^= 0x01
    with pytest.raises(CryptoError, match="AEAD authentication failed"):
        decode_and_verify_stream([bytes(tampered)], reloaded, pipeline=dec_pipe)

    # Truncated ciphertext fails closed.
    with pytest.raises(CryptoError, match="truncated|AEAD authentication failed"):
        decode_and_verify_stream([ciphertext[:-10]], reloaded, pipeline=dec_pipe)


def test_aws_kms_envelope_encrypt_only_and_decrypt_roundtrip() -> None:
    kms_backup = _FakeKmsClient(allow_decrypt=False)
    enc_pipe = PipelineConfig(
        compression="zstd",
        compression_level=3,
        encryption="aws-kms",
        kms_key_id="arn:aws:kms:us-east-1:111122223333:key/backup-key",
    )
    encoder = StreamingBackupEncoder(enc_pipe, kms_client=kms_backup)
    ciphertext = b"".join(encoder.encode([SECRET_NQUADS]))
    assert kms_backup.calls == ["generate_data_key"]
    assert b"top-secret-clinical-term" not in ciphertext

    manifest = _make_manifest(encoder=encoder, encryption="aws-kms")
    assert manifest.encryption_metadata["kms_key_id"] == "arn:aws:kms:us-east-1:111122223333:key/backup-key"

    # Enable decrypt on restore role and verify full plaintext recovery.
    kms_backup.allow_decrypt = True
    out = io.BytesIO()
    decode_and_verify_stream([ciphertext], manifest, sink=out, pipeline=enc_pipe, kms_client=kms_backup)
    assert out.getvalue() == SECRET_NQUADS
    assert kms_backup.calls == ["generate_data_key", "decrypt"]


def test_encryption_config_and_payload_key_suffix(tmp_path: Path) -> None:
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    assert build_payload_key("default", now, "daily", "zstd", encryption="none").endswith(".nq.zst")
    assert build_payload_key("default", now, "daily", "zstd", encryption="x25519").endswith(".nq.zst.enc")
    assert build_payload_key("default", now, "daily", "zstd", encryption="aws-kms").endswith(".nq.zst.enc")

    # Plaintext x25519_private_key in config file is rejected fail-closed.
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text(
        '[pipeline]\nencryption = "x25519"\nx25519_private_key = "plaintext-privkey"\n',
        encoding="utf-8",
    )
    with pytest.raises(BackupConfigError, match="plaintext secrets in config files are rejected"):
        load_backup_config(config_path=bad_cfg, env={})
