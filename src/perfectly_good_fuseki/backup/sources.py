"""Backup data sources (`http-stream`, `admin-api`, `offline-tdb2`) and live restore uploader."""

import contextlib
import http.client
import json
import os
import ssl
import subprocess
import time
import urllib.parse
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from perfectly_good_fuseki.backup.config import FusekiSourceConfig, SecretRef, validate_dataset_name
from perfectly_good_fuseki.container import detect_runtime
from perfectly_good_fuseki.http_client import basic_auth_header


class BackupSourceError(RuntimeError):
    """Raised when reading from or writing to a Fuseki source fails."""


def _parse_url(url: str) -> tuple[str, str, int, str]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise BackupSourceError(f"invalid Fuseki URL: {url!r}")
    port = parsed.port or (443 if scheme == "https" else 80)
    base_path = parsed.path.rstrip("/")
    return scheme, parsed.hostname, port, base_path


def _open_connection(cfg: FusekiSourceConfig) -> tuple[http.client.HTTPConnection, str]:
    scheme, host, port, base_path = _parse_url(cfg.url)
    if scheme == "https":
        if cfg.verify_tls:
            cafile = str(cfg.ca_bundle) if cfg.ca_bundle is not None else None
            ctx = ssl.create_default_context(cafile=cafile)
        else:
            ctx = ssl._create_unverified_context()  # noqa: S323 - explicit operator opt-out via verify_tls=False
        return http.client.HTTPSConnection(host, port, timeout=cfg.timeout_seconds, context=ctx), base_path
    return http.client.HTTPConnection(host, port, timeout=cfg.timeout_seconds), base_path


def _auth_header_for(username: str, secret_ref: SecretRef | None) -> dict[str, str]:
    if secret_ref is None:
        return {}
    secret = secret_ref.resolve()
    return {"Authorization": basic_auth_header(username, secret.get_secret_value())}


def _admin_auth_header(cfg: FusekiSourceConfig) -> dict[str, str]:
    if cfg.admin_password is not None:
        return _auth_header_for(cfg.admin_username, cfg.admin_password)
    if cfg.password is not None and cfg.username == cfg.admin_username:
        return _auth_header_for(cfg.username, cfg.password)
    return {}


def _request_json(
    cfg: FusekiSourceConfig,
    method: str,
    rel_path: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, str]:
    conn, base_path = _open_connection(cfg)
    req_headers = {"Accept": "application/json", **(headers or {})}
    try:
        conn.request(method, f"{base_path}{rel_path}", headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        parsed: Any = None
        if raw.strip():
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(raw)
        return resp.status, parsed, raw
    except (http.client.HTTPException, OSError) as exc:
        raise BackupSourceError(f"HTTP {method} {cfg.url}{rel_path} failed: {exc}") from exc
    finally:
        conn.close()


def discover_datasets(cfg: FusekiSourceConfig) -> list[str]:
    """Enumerate datasets via `GET /$/datasets` (requires `admin` credentials)."""
    headers = _admin_auth_header(cfg)
    if not headers:
        raise BackupSourceError(
            "discovering datasets via GET /$/datasets requires admin credentials "
            "(set source.admin_password or PGFUSEKI_BACKUP_ADMIN_PASSWORD)"
        )
    status, data, raw = _request_json(cfg, "GET", "/$/datasets", headers=headers)
    if status != 200 or not isinstance(data, dict):
        snippet = raw.strip()[:200]
        raise BackupSourceError(f"GET /$/datasets returned HTTP {status}: {snippet}")

    names: list[str] = []
    for entry in data.get("datasets", []):
        if isinstance(entry, dict) and entry.get("ds.name"):
            names.append(validate_dataset_name(str(entry["ds.name"])))
    unique = sorted(set(names))
    if not unique:
        raise BackupSourceError("GET /$/datasets returned zero datasets")
    return unique


def fetch_fuseki_version(cfg: FusekiSourceConfig) -> str:
    """Best-effort query of `/$/server` to stamp `fuseki_version` in the manifest."""
    headers = _admin_auth_header(cfg)
    if not headers:
        return "unknown"
    try:
        status, data, _ = _request_json(cfg, "GET", "/$/server", headers=headers)
    except BackupSourceError:
        return "unknown"
    if status == 200 and isinstance(data, dict) and data.get("version"):
        return str(data["version"])
    return "unknown"


def stream_http_nquads(
    cfg: FusekiSourceConfig,
    dataset: str,
    *,
    chunk_size: int = 65536,
) -> Iterator[bytes]:
    """Stream a single MVCC-consistent N-Quads snapshot from `GET /{dataset}/get`."""
    ds = validate_dataset_name(dataset)
    conn, base_path = _open_connection(cfg)
    headers = {
        "Accept": "application/n-quads",
        **_auth_header_for(cfg.username, cfg.password),
    }
    path = f"{base_path}/{ds}/get"
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            body_preview = resp.read(512).decode("utf-8", errors="replace").strip()
            raise BackupSourceError(
                f"GET {cfg.url}{path} returned HTTP {resp.status} (user={cfg.username!r}): {body_preview}"
            )
        raw_ct = resp.getheader("Content-Type") or ""
        media_type = raw_ct.split(";", 1)[0].strip().lower()
        if media_type != "application/n-quads":
            body_preview = resp.read(512).decode("utf-8", errors="replace").strip()
            raise BackupSourceError(
                f"GET {cfg.url}{path} returned unexpected Content-Type {raw_ct!r} "
                f"(expected 'application/n-quads'): {body_preview}"
            )
        expected_len: int | None = None
        if not resp.chunked:
            raw_cl = resp.getheader("Content-Length")
            if raw_cl is not None:
                try:
                    expected_len = int(raw_cl.strip())
                except ValueError as exc:
                    raise BackupSourceError(f"GET {cfg.url}{path} returned invalid Content-Length: {raw_cl!r}") from exc

        bytes_read = 0
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            bytes_read += len(chunk)
            yield chunk

        if not resp.chunked:
            if resp.length not in (None, 0):
                raise BackupSourceError(
                    f"truncated HTTP export from GET {cfg.url}{path}: "
                    f"connection closed with {resp.length} unread byte(s) remaining (received {bytes_read})"
                )
            if expected_len is not None and bytes_read != expected_len:
                raise BackupSourceError(
                    f"truncated HTTP export from GET {cfg.url}{path}: "
                    f"expected {expected_len} byte(s), received {bytes_read}"
                )
    except (http.client.HTTPException, OSError) as exc:
        raise BackupSourceError(f"streaming GET {cfg.url}{path} failed: {exc}") from exc
    finally:
        conn.close()


def _stream_gzip_chunks(raw_chunks: Iterator[bytes], *, max_output_chunk: int = 65536) -> Iterator[bytes]:
    decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    try:
        for chunk in raw_chunks:
            if not chunk:
                continue
            pending = chunk
            while pending:
                out = decompressor.decompress(pending, max_output_chunk)
                if out:
                    yield out
                pending = decompressor.unconsumed_tail
        while True:
            tail = decompressor.flush(max_output_chunk)
            if not tail:
                break
            yield tail
        if not decompressor.eof:
            raise BackupSourceError("truncated gzip stream from admin-api backup file")
    except zlib.error as exc:
        raise BackupSourceError(f"failed to decompress admin-api backup file: {exc}") from exc


def _resolve_volume_mount(cfg: FusekiSourceConfig, *, read_only: bool = True) -> str:
    suffix = ":ro" if read_only else ""
    if cfg.data_volume:
        return f"{cfg.data_volume}:/fuseki/data{suffix}"
    if cfg.data_dir is not None:
        return f"{cfg.data_dir.resolve()}:/fuseki/data{suffix}"
    raise BackupSourceError(
        "offline-tdb2 and container-backed admin-api sources require source.data_volume or source.data_dir"
    )


def stream_admin_api_nquads(
    cfg: FusekiSourceConfig,
    dataset: str,
    *,
    chunk_size: int = 65536,
    runtime: str | None = None,
    image: str | None = None,
    poll_timeout: float = 300.0,
) -> Iterator[bytes]:
    """Trigger `POST /$/backup/{dataset}`, await `/$/tasks/{id}`, and stream the resulting `.nq.gz` as N-Quads."""
    ds = validate_dataset_name(dataset)
    headers = _admin_auth_header(cfg)
    if not headers:
        raise BackupSourceError(
            "admin-api backup requires admin credentials (set source.admin_password or PGFUSEKI_BACKUP_ADMIN_PASSWORD)"
        )

    status, data, raw = _request_json(cfg, "POST", f"/$/backup/{ds}", headers=headers)
    if status != 200 or not isinstance(data, dict) or not data.get("taskId"):
        raise BackupSourceError(f"POST /$/backup/{ds} returned HTTP {status}: {raw.strip()[:200]}")

    task_id = str(data["taskId"])
    deadline = time.monotonic() + poll_timeout
    while True:
        t_status, t_data, t_raw = _request_json(cfg, "GET", f"/$/tasks/{task_id}", headers=headers)
        if t_status != 200 or not isinstance(t_data, dict):
            raise BackupSourceError(f"GET /$/tasks/{task_id} returned HTTP {t_status}: {t_raw.strip()[:200]}")
        if t_data.get("finished"):
            if t_data.get("success") is False:
                raise BackupSourceError(f"Fuseki backup task {task_id} reported failure: {t_data}")
            break
        if time.monotonic() >= deadline:
            raise BackupSourceError(f"Fuseki backup task {task_id} did not finish within {poll_timeout:.0f}s")
        time.sleep(0.5)

    # Read the newest <ds>_*.nq.gz either from host bind dir or via ephemeral container reading the volume.
    if cfg.data_dir is not None:
        backups_dir = cfg.data_dir.resolve() / "backups"
        candidates = sorted(
            backups_dir.glob(f"{ds}_*.nq.gz"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            raise BackupSourceError(f"no {ds}_*.nq.gz backup file found in {backups_dir}")
        newest = candidates[0]

        def _file_chunks() -> Iterator[bytes]:
            with newest.open("rb") as fh:
                while True:
                    block = fh.read(chunk_size)
                    if not block:
                        break
                    yield block

        yield from _stream_gzip_chunks(_file_chunks())
        return

    eff_image = image or cfg.image
    if not eff_image:
        raise BackupSourceError("reading admin-api backup from a container volume requires source.image / --image")
    rt = detect_runtime(runtime)
    mount_spec = _resolve_volume_mount(cfg, read_only=True)
    cmd = [
        rt,
        "run",
        "--rm",
        "--read-only",
        "--tmpfs",
        "/tmp:mode=1777",  # noqa: S108 - container tmpfs mountpoint
        "-v",
        mount_spec,
        "--entrypoint",
        "sh",
        eff_image,
        "-c",
        'set -eu; f=$(ls -t "$1"/"$2"_*.nq.gz 2>/dev/null | head -n 1); test -n "$f"; exec cat "$f"',
        "_",
        cfg.backup_dir_in_container,
        ds,
    ]
    yield from _stream_gzip_chunks(_stream_subprocess_stdout(cmd, chunk_size=chunk_size, label="admin-api cat"))


def _stream_subprocess_stdout(cmd: list[str], *, chunk_size: int, label: str) -> Iterator[bytes]:
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise BackupSourceError(f"failed to start {label} process: {exc}") from exc

    if proc.stdout is None or proc.stderr is None:
        raise BackupSourceError(f"{label} process did not expose stdout/stderr pipes")
    try:
        while True:
            chunk = proc.stdout.read(chunk_size)
            if not chunk:
                break
            yield chunk
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip()
        rc = proc.wait()
        if rc != 0:
            raise BackupSourceError(f"{label} failed (exit {rc}): {stderr_text}")
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    finally:
        proc.stdout.close()
        proc.stderr.close()


def stream_offline_tdb2_nquads(
    cfg: FusekiSourceConfig,
    dataset: str,
    *,
    chunk_size: int = 65536,
    runtime: str | None = None,
    image: str | None = None,
) -> Iterator[bytes]:
    """Stream plain N-Quads to stdout from offline `tdb2.tdbdump --loc=/fuseki/data/{dataset} --stream=nquads`."""
    ds = validate_dataset_name(dataset)
    eff_image = image or cfg.image
    if not eff_image:
        raise BackupSourceError("offline-tdb2 source requires source.image / --image")
    rt = detect_runtime(runtime)
    # TDB2 CLI acquires an exclusive `tdb.lock` file lock, requiring a writable `/fuseki/data` mount.
    mount_spec = _resolve_volume_mount(cfg, read_only=False)
    cmd = [
        rt,
        "run",
        "--rm",
        "--read-only",
        "--tmpfs",
        "/tmp:mode=1777",  # noqa: S108 - container tmpfs mountpoint
        "-v",
        mount_spec,
        "--entrypoint",
        "tdb2.tdbdump",
        eff_image,
        f"--loc=/fuseki/data/{ds}",
        "--stream=nquads",
    ]
    yield from _stream_subprocess_stdout(cmd, chunk_size=chunk_size, label="tdb2.tdbdump")


def put_live_nquads(
    cfg: FusekiSourceConfig,
    dataset: str,
    nquads_path: Path,
    *,
    username: str | None = None,
    password_ref: SecretRef | None = None,
) -> int:
    """Stream a verified N-Quads file to Fuseki via `PUT /{dataset}/data`."""
    ds = validate_dataset_name(dataset)
    eff_user = username or cfg.username
    eff_secret = password_ref if password_ref is not None else cfg.password
    if eff_secret is None and cfg.admin_password is not None:
        eff_user = cfg.admin_username
        eff_secret = cfg.admin_password

    file_size = os.path.getsize(nquads_path)
    conn, base_path = _open_connection(cfg)
    headers = {
        "Content-Type": "application/n-quads",
        "Content-Length": str(file_size),
        **_auth_header_for(eff_user, eff_secret),
    }
    path = f"{base_path}/{ds}/data"
    try:
        with nquads_path.open("rb") as fh:
            conn.request("PUT", path, body=fh, headers=headers)
            resp = conn.getresponse()
            body_preview = resp.read(512).decode("utf-8", errors="replace").strip()
            if resp.status not in {200, 201, 204}:
                raise BackupSourceError(
                    f"PUT {cfg.url}{path} returned HTTP {resp.status} (user={eff_user!r}): {body_preview}"
                )
            return resp.status
    except (http.client.HTTPException, OSError) as exc:
        raise BackupSourceError(f"streaming PUT {cfg.url}{path} failed: {exc}") from exc
    finally:
        conn.close()
