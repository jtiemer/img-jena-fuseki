"""Streaming compression (`compression.zstd`/gzip/none), encryption hook, and dual SHA-256 verification."""

import compression.zstd as zstd
import hashlib
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, BinaryIO, Protocol

from perfectly_good_fuseki.backup.config import CompressionKind, EncryptionKind, PipelineConfig
from perfectly_good_fuseki.backup.manifest import BackupManifest


class PipelineError(RuntimeError):
    """Raised when streaming compression, decompression, or transform fails."""


class IntegrityError(PipelineError):
    """Raised when payload or plaintext SHA-256 or byte counts fail verification."""


class StreamTransform(Protocol):
    """Pluggable streaming transform stage (used for encryption/decryption hooks in #143)."""

    def update(self, data: bytes) -> bytes: ...

    def finalize(self) -> bytes: ...


class NoOpTransform:
    """Identity transform used when `encryption == "none"`."""

    def update(self, data: bytes) -> bytes:
        return data

    def finalize(self) -> bytes:
        return b""


def build_encryptor(encryption: EncryptionKind) -> StreamTransform:
    """Instantiate the configured encryption transform stage."""
    if encryption == "none":
        return NoOpTransform()
    raise PipelineError(f"unsupported encryption mode: {encryption!r}")


def build_decryptor(encryption: EncryptionKind) -> StreamTransform:
    """Instantiate the configured decryption transform stage."""
    if encryption == "none":
        return NoOpTransform()
    raise PipelineError(f"unsupported decryption mode: {encryption!r}")


class _NQuadLineCounter:
    """Incrementally count non-empty, non-comment N-Quad lines across arbitrary chunk boundaries."""

    __slots__ = ("_pending", "count")

    def __init__(self) -> None:
        self._pending = b""
        self.count = 0

    def _account_line(self, line: bytes) -> None:
        stripped = line.strip()
        if stripped and not stripped.startswith(b"#"):
            self.count += 1

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        buf = self._pending + chunk
        lines = buf.split(b"\n")
        self._pending = lines.pop()
        for line in lines:
            self._account_line(line)

    def finish(self) -> int:
        if self._pending:
            self._account_line(self._pending)
            self._pending = b""
        return self.count


@dataclass(frozen=True)
class EncodeStats:
    """Finalized cryptographic digests and counters produced by a streaming backup pass."""

    plaintext_sha256: str
    payload_sha256: str
    plaintext_bytes: int
    payload_bytes: int
    quad_count: int


@dataclass(frozen=True)
class DecodeStats:
    """Finalized digests and byte counts observed during streaming verification/restore."""

    plaintext_sha256: str
    payload_sha256: str
    plaintext_bytes: int
    payload_bytes: int


class _ZstdStreamCompressor:
    def __init__(self, level: int) -> None:
        self._comp = zstd.ZstdCompressor(level=level)

    def update(self, data: bytes) -> bytes:
        return self._comp.compress(data)

    def finalize(self) -> bytes:
        return self._comp.flush()


class _GzipStreamCompressor:
    def __init__(self, level: int) -> None:
        self._comp = zlib.compressobj(level=level, method=zlib.DEFLATED, wbits=16 + zlib.MAX_WBITS)

    def update(self, data: bytes) -> bytes:
        return self._comp.compress(data)

    def finalize(self) -> bytes:
        return self._comp.flush()


class _ZstdStreamDecompressor:
    def __init__(self) -> None:
        self._decomp = zstd.ZstdDecompressor()

    def update(self, data: bytes) -> bytes:
        try:
            return self._decomp.decompress(data)
        except zstd.ZstdError as exc:
            raise PipelineError(f"zstd decompression failed: {exc}") from exc

    def finalize(self) -> bytes:
        if not self._decomp.eof:
            raise PipelineError("truncated zstd stream (EOF frame marker missing)")
        return b""


class _GzipStreamDecompressor:
    def __init__(self) -> None:
        self._decomp = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)

    def update(self, data: bytes) -> bytes:
        try:
            return self._decomp.decompress(data)
        except zlib.error as exc:
            raise PipelineError(f"gzip decompression failed: {exc}") from exc

    def finalize(self) -> bytes:
        try:
            tail = self._decomp.flush()
        except zlib.error as exc:
            raise PipelineError(f"gzip stream flush failed: {exc}") from exc
        if not self._decomp.eof:
            raise PipelineError("truncated gzip stream (EOF trailer missing)")
        return tail


def _make_compressor(kind: CompressionKind, level: int) -> StreamTransform:
    if kind == "zstd":
        return _ZstdStreamCompressor(level)
    if kind == "gzip":
        return _GzipStreamCompressor(level)
    if kind == "none":
        return NoOpTransform()
    raise PipelineError(f"unsupported compression: {kind!r}")


def _make_decompressor(kind: CompressionKind) -> StreamTransform:
    if kind == "zstd":
        return _ZstdStreamDecompressor()
    if kind == "gzip":
        return _GzipStreamDecompressor()
    if kind == "none":
        return NoOpTransform()
    raise PipelineError(f"unsupported compression: {kind!r}")


class StreamingBackupEncoder:
    """Single-pass streaming encoder: N-Quads -> compress -> [encrypt] -> dual SHA-256."""

    def __init__(self, pipeline: PipelineConfig, *, kms_client: Any | None = None) -> None:
        self._pipeline = pipeline
        self._kms_client = kms_client
        self._stats: EncodeStats | None = None
        self._encryption_metadata: dict[str, Any] = {}

    @property
    def stats(self) -> EncodeStats:
        if self._stats is None:
            raise PipelineError("encoder stream has not finished yet")
        return self._stats

    @property
    def encryption_metadata(self) -> dict[str, Any]:
        return dict(self._encryption_metadata)

    def encode(self, plaintext_chunks: Iterable[bytes]) -> Iterator[bytes]:
        plaintext_hasher = hashlib.sha256()
        payload_hasher = hashlib.sha256()
        plaintext_bytes = 0
        payload_bytes = 0
        counter = _NQuadLineCounter()

        compressor = _make_compressor(self._pipeline.compression, self._pipeline.compression_level)
        if self._pipeline.encryption == "none":
            encryptor: StreamTransform = NoOpTransform()
            self._encryption_metadata = {}
        else:
            from perfectly_good_fuseki.backup.crypto import create_encryption_session

            encryptor, self._encryption_metadata = create_encryption_session(
                self._pipeline, kms_client=self._kms_client
            )
        for chunk in plaintext_chunks:
            if not chunk:
                continue
            plaintext_hasher.update(chunk)
            plaintext_bytes += len(chunk)
            counter.feed(chunk)

            compressed = compressor.update(chunk)
            if compressed:
                transformed = encryptor.update(compressed)
                if transformed:
                    payload_hasher.update(transformed)
                    payload_bytes += len(transformed)
                    yield transformed

        tail_comp = compressor.finalize()
        if tail_comp:
            transformed = encryptor.update(tail_comp)
            if transformed:
                payload_hasher.update(transformed)
                payload_bytes += len(transformed)
                yield transformed

        tail_enc = encryptor.finalize()
        if tail_enc:
            payload_hasher.update(tail_enc)
            payload_bytes += len(tail_enc)
            yield tail_enc

        quad_count = counter.finish()
        self._stats = EncodeStats(
            plaintext_sha256=plaintext_hasher.hexdigest(),
            payload_sha256=payload_hasher.hexdigest(),
            plaintext_bytes=plaintext_bytes,
            payload_bytes=payload_bytes,
            quad_count=quad_count,
        )


def decode_and_verify_stream(
    payload_chunks: Iterable[bytes],
    manifest: BackupManifest,
    *,
    sink: BinaryIO | None = None,
    pipeline: PipelineConfig | None = None,
    kms_client: Any | None = None,
) -> DecodeStats:
    """Stream payload -> decrypt -> decompress -> optional sink while verifying dual SHA-256 digests."""
    payload_hasher = hashlib.sha256()
    plaintext_hasher = hashlib.sha256()
    payload_bytes = 0
    plaintext_bytes = 0

    if manifest.encryption == "none":
        decryptor: StreamTransform = NoOpTransform()
    else:
        from perfectly_good_fuseki.backup.crypto import create_decryption_session

        decryptor = create_decryption_session(manifest, pipeline or PipelineConfig(), kms_client=kms_client)
    decompressor = _make_decompressor(manifest.compression)
    for chunk in payload_chunks:
        if not chunk:
            continue
        payload_hasher.update(chunk)
        payload_bytes += len(chunk)

        decrypted = decryptor.update(chunk)
        if decrypted:
            plain = decompressor.update(decrypted)
            if plain:
                plaintext_hasher.update(plain)
                plaintext_bytes += len(plain)
                if sink is not None:
                    sink.write(plain)

    tail_dec = decryptor.finalize()
    if tail_dec:
        plain = decompressor.update(tail_dec)
        if plain:
            plaintext_hasher.update(plain)
            plaintext_bytes += len(plain)
            if sink is not None:
                sink.write(plain)

    tail_plain = decompressor.finalize()
    if tail_plain:
        plaintext_hasher.update(tail_plain)
        plaintext_bytes += len(tail_plain)
        if sink is not None:
            sink.write(tail_plain)

    got_payload_sha = payload_hasher.hexdigest()
    got_plaintext_sha = plaintext_hasher.hexdigest()

    if got_payload_sha != manifest.payload_sha256:
        raise IntegrityError(f"payload SHA-256 mismatch: expected {manifest.payload_sha256}, got {got_payload_sha}")
    if payload_bytes != manifest.payload_bytes:
        raise IntegrityError(f"payload byte count mismatch: expected {manifest.payload_bytes}, got {payload_bytes}")
    if got_plaintext_sha != manifest.plaintext_sha256:
        raise IntegrityError(
            f"plaintext SHA-256 mismatch: expected {manifest.plaintext_sha256}, got {got_plaintext_sha}"
        )
    if plaintext_bytes != manifest.plaintext_bytes:
        raise IntegrityError(
            f"plaintext byte count mismatch: expected {manifest.plaintext_bytes}, got {plaintext_bytes}"
        )

    return DecodeStats(
        plaintext_sha256=got_plaintext_sha,
        payload_sha256=got_payload_sha,
        plaintext_bytes=plaintext_bytes,
        payload_bytes=payload_bytes,
    )
