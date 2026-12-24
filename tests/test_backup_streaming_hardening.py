"""Offline unit tests for Wave 2 streaming backup integrity & memory bounds (#172, #173)."""

import gzip
import io
import os
import socket
import struct
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from perfectly_good_fuseki.backup import (
    MANIFEST_SCHEMA_VERSION,
    BackupConfig,
    BackupManifest,
    BackupSourceError,
    CryptoError,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    IntegrityError,
    PipelineConfig,
    SecretRef,
    StreamingBackupEncoder,
    decode_and_verify_stream,
    run_backup,
)
from perfectly_good_fuseki.backup.crypto import STREAM_CHUNK_SIZE, STREAM_MAGIC, ChunkedAeadDecryptor
from perfectly_good_fuseki.backup.manifest import format_utc_iso
from perfectly_good_fuseki.backup.pipeline import _NQuadLineCounter
from perfectly_good_fuseki.backup.sources import _stream_gzip_chunks, stream_http_nquads

NQUAD_RECORD_A = b'<http://example.org/s1> <http://example.org/p> "alpha" .\n'
NQUAD_RECORD_B = b'<http://example.org/s2> <http://example.org/p> "beta" .\n'


def _serve_raw_http_once(raw_response: bytes) -> tuple[str, threading.Thread]:
    """Listen on an ephemeral TCP port, send `raw_response` verbatim to one client, and close immediately."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _worker() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(5.0)
                # Drain request headers before sending response.
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                conn.sendall(raw_response)
        finally:
            srv.close()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return f"http://127.0.0.1:{port}", t


# ── #172 (F06): Truncated HTTP Exports & Content-Type Validation ─────────────


@pytest.mark.parametrize(
    ("label", "body_sent", "declared_len"),
    [
        ("record_boundary_eof", NQUAD_RECORD_A, len(NQUAD_RECORD_A) + len(NQUAD_RECORD_B)),
        ("mid_record_eof", NQUAD_RECORD_A[:20], len(NQUAD_RECORD_A)),
    ],
)
def test_http_stream_rejects_premature_fixed_length_eof_and_publishes_nothing(
    tmp_path: Path, label: str, body_sent: bytes, declared_len: int
) -> None:
    raw = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/n-quads; charset=utf-8\r\n"
        + f"Content-Length: {declared_len}\r\n".encode("ascii")
        + b"Connection: close\r\n\r\n"
        + body_sent
    )
    url, thread = _serve_raw_http_once(raw)
    cfg = BackupConfig(
        source=FusekiSourceConfig(
            url=url,
            datasets=("default",),
            password=SecretRef("direct", "pw"),
        ),
        target=FilesystemTargetConfig(path=tmp_path / f"store-{label}"),
    )
    with pytest.raises(BackupSourceError, match="truncated HTTP export"):
        run_backup(cfg)
    thread.join(timeout=5.0)
    assert list((tmp_path / f"store-{label}").rglob("*.manifest.json")) == []


def test_http_stream_accepts_complete_fixed_chunked_and_empty_exports() -> None:
    # 1. Complete fixed-length with Content-Type parameter.
    full_body = NQUAD_RECORD_A + NQUAD_RECORD_B
    raw_fixed = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/n-quads; charset=utf-8\r\n"
        + f"Content-Length: {len(full_body)}\r\n".encode("ascii")
        + b"Connection: close\r\n\r\n"
        + full_body
    )
    url1, t1 = _serve_raw_http_once(raw_fixed)
    assert b"".join(stream_http_nquads(FusekiSourceConfig(url=url1), "default", chunk_size=17)) == full_body
    t1.join(timeout=5.0)

    # 2. Complete chunked transfer.
    raw_chunked = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/n-quads\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n"
        + f"{len(NQUAD_RECORD_A):x}\r\n".encode("ascii")
        + NQUAD_RECORD_A
        + b"\r\n"
        + f"{len(NQUAD_RECORD_B):x}\r\n".encode("ascii")
        + NQUAD_RECORD_B
        + b"\r\n0\r\n\r\n"
    )
    url2, t2 = _serve_raw_http_once(raw_chunked)
    assert b"".join(stream_http_nquads(FusekiSourceConfig(url=url2), "default", chunk_size=17)) == full_body
    t2.join(timeout=5.0)

    # 3. Valid empty dataset (Content-Length: 0).
    raw_empty = b"HTTP/1.1 200 OK\r\nContent-Type: application/n-quads\r\nContent-Length: 0\r\n\r\n"
    url3, t3 = _serve_raw_http_once(raw_empty)
    assert b"".join(stream_http_nquads(FusekiSourceConfig(url=url3), "default")) == b""
    t3.join(timeout=5.0)


def test_http_stream_rejects_truncated_chunked_and_unexpected_content_type(tmp_path: Path) -> None:
    # 1. Truncated chunked transfer (missing terminating 0\r\n\r\n).
    raw_trunc_chunked = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/n-quads\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n"
        + f"{len(NQUAD_RECORD_A):x}\r\n".encode("ascii")
        + NQUAD_RECORD_A
        + b"\r\n"
    )
    url1, t1 = _serve_raw_http_once(raw_trunc_chunked)
    with pytest.raises(BackupSourceError):
        b"".join(stream_http_nquads(FusekiSourceConfig(url=url1), "default"))
    t1.join(timeout=5.0)

    # 2. Proxy HTML login page with HTTP 200 must be rejected and publish zero manifests.
    html = b"<html><body>Sign in</body></html>"
    raw_html = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        + f"Content-Length: {len(html)}\r\n".encode("ascii")
        + b"\r\n"
        + html
    )
    url2, t2 = _serve_raw_http_once(raw_html)
    cfg = BackupConfig(
        source=FusekiSourceConfig(url=url2, datasets=("default",)),
        target=FilesystemTargetConfig(path=tmp_path / "html-store"),
    )
    with pytest.raises(BackupSourceError, match="unexpected Content-Type"):
        run_backup(cfg)
    t2.join(timeout=5.0)
    assert list((tmp_path / "html-store").rglob("*.manifest.json")) == []


# ── #173 (F11): AEAD Frame Bounds, Bounded Decompression & O(1) Line Counter ─


@pytest.mark.parametrize("bad_len", [0, 1, 15, STREAM_CHUNK_SIZE + 17, 0xFFFFFFFF])
def test_aead_decryptor_rejects_illegal_frame_lengths_immediately(bad_len: int) -> None:
    dek = os.urandom(32)
    dec = ChunkedAeadDecryptor(dek)
    # Feed magic + 4-byte illegal frame length (split byte-by-byte to cover split-header path too).
    header = STREAM_MAGIC + struct.pack(">I", bad_len)
    with pytest.raises(CryptoError, match="invalid encrypted backup frame length"):
        for i in range(len(header)):
            dec.update(header[i : i + 1])


@pytest.mark.parametrize("compression", ["zstd", "gzip"])
def test_bounded_decompression_and_incremental_plaintext_ceiling(compression: str) -> None:
    # 2 MiB of highly compressible repeated N-Quads compresses to < 4 KiB.
    big_plain = NQUAD_RECORD_A * 35_000
    pipe = PipelineConfig(compression=compression, compression_level=3, chunk_size=65536)  # type: ignore[arg-type]
    encoder = StreamingBackupEncoder(pipe)
    payload = b"".join(encoder.encode([big_plain]))
    stats = encoder.stats
    assert len(payload) < 16_384  # High compression ratio (>100x).

    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    manifest = BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        dataset="default",
        created_at=format_utc_iso(now),
        tier="daily",
        source_mode="http-stream",
        format="n-quads",
        compression=compression,  # type: ignore[arg-type]
        compression_level=3,
        encryption="none",
        plaintext_sha256=stats.plaintext_sha256,
        payload_sha256=stats.payload_sha256,
        plaintext_bytes=stats.plaintext_bytes,
        payload_bytes=stats.payload_bytes,
        quad_count=stats.quad_count,
        fuseki_version="6.4.0",
        retain_until=format_utc_iso(now),
    )

    class _BoundedRecordingSink(io.RawIOBase):
        def __init__(self) -> None:
            self.max_write = 0
            self.total_written = 0

        def write(self, b: bytes | bytearray | memoryview) -> int:  # type: ignore[override]
            n = len(b)
            self.max_write = max(self.max_write, n)
            self.total_written += n
            return n

    sink = _BoundedRecordingSink()
    decode_and_verify_stream([payload], manifest, sink=sink, pipeline=pipe)  # type: ignore[arg-type]
    assert sink.total_written == len(big_plain)
    assert sink.max_write <= 65536

    # Claiming a smaller plaintext_bytes ceiling must abort mid-stream before writing full expansion!
    low_ceiling_manifest = BackupManifest(**{**manifest.as_dict(), "plaintext_bytes": 131_072})
    sink2 = _BoundedRecordingSink()
    with pytest.raises(IntegrityError, match="decompressed plaintext exceeded declared manifest ceiling"):
        decode_and_verify_stream([payload], low_ceiling_manifest, sink=sink2, pipeline=pipe)  # type: ignore[arg-type]
    assert sink2.total_written <= 131_072


def test_admin_api_gzip_decompression_yields_bounded_chunks() -> None:
    big_plain = NQUAD_RECORD_A * 20_000  # ~1.1 MiB
    gz_bytes = gzip.compress(big_plain, compresslevel=6)
    chunks = list(_stream_gzip_chunks(iter([gz_bytes]), max_output_chunk=32768))
    assert b"".join(chunks) == big_plain
    assert max(len(c) for c in chunks) <= 32768


def test_nquad_line_counter_constant_memory_and_boundary_semantics() -> None:
    sample = (
        b"   \r\n"
        b"  # leading-space comment\n"
        b"# top-level comment\n"
        b'<http://ex/1> <http://ex/p> "one" .\r\n'
        b'\t  <http://ex/2> <http://ex/p> "two" .\n'
        b"\n"
        b'<http://ex/3> <http://ex/p> "no-trailing-nl" .'
    )
    for step in (1, 2, 5, 13, len(sample)):
        counter = _NQuadLineCounter()
        for i in range(0, len(sample), step):
            counter.feed(sample[i : i + step])
        assert counter.finish() == 3, f"failed for chunk step={step}"

    # Multi-megabyte single N-Quad literal must count in O(1) memory and linear time.
    counter_big = _NQuadLineCounter()
    t0 = time.monotonic()
    counter_big.feed(b'<http://ex/big> <http://ex/p> "')
    block = b"A" * 65536
    for _ in range(64):  # 4 MiB single line
        counter_big.feed(block)
    counter_big.feed(b'" .\n')
    elapsed = time.monotonic() - t0
    assert counter_big.finish() == 1
    assert elapsed < 1.0, f"unexpected quadratic slowdown on 4 MiB line ({elapsed:.2f}s)"
