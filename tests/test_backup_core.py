"""Comprehensive offline unit tests for the backup/restore engine (#141)."""

import base64
import http.server
import io
import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from perfectly_good_fuseki.backup import (
    MANIFEST_SCHEMA_VERSION,
    BackupConfig,
    BackupConfigError,
    BackupManifest,
    BackupSourceError,
    FilesystemBackupTarget,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    IntegrityError,
    ManifestError,
    PipelineConfig,
    PipelineError,
    PutObjectMetadata,
    RestoreError,
    RetentionConfig,
    RetentionTier,
    SecretRef,
    SecretValue,
    StreamingBackupEncoder,
    TargetError,
    build_payload_key,
    decode_and_verify_stream,
    list_backups,
    load_backup_config,
    manifest_key_for_payload,
    resolve_tier,
    run_backup,
    run_restore,
    verify_backup,
)
from perfectly_good_fuseki.backup.engine import emit_log
from perfectly_good_fuseki.backup.manifest import sanitize_object_key
from perfectly_good_fuseki.cli import main

SAMPLE_NQUADS = (
    b"# leading comment ignored by quad counter\n"
    b'<http://example.org/s1> <http://www.w3.org/2000/01/rdf-schema#label> "Alpha Concept" .\n'
    b"\n"
    b'<http://example.org/s2> <http://www.w3.org/2000/01/rdf-schema#label> "Named Concept" <http://example.org/g1> .\n'
    b'<http://example.org/s3> <http://www.w3.org/2004/02/skos/core#prefLabel> "Preferred Term" .\n'
)


# ── Configuration, Precedence & Fail-Closed Secret Validation ────────────────


def test_config_loads_toml_and_yaml_with_precedence(tmp_path: Path) -> None:
    pw_file = tmp_path / "backup.pw"
    pw_file.write_text("file-secret\n", encoding="utf-8")

    toml_cfg = tmp_path / "backup.toml"
    toml_cfg.write_text(
        f"""
log_format = "json"

[source]
mode = "http-stream"
url = "http://fuseki.internal:3030/"
datasets = ["kb_main", "kb_aux"]
username = "backup_user"
password = "file://{pw_file}"

[pipeline]
compression = "zstd"
compression_level = 9

[retention]
timezone = "Europe/Berlin"
min_keep_per_dataset = 2

[[retention.tiers]]
name = "quarterly"
match = "day_of_month=1,month=1|4|7|10"
retain_days = 180
keep_count = 4
lock_mode = "COMPLIANCE"
storage_class = "GLACIER_IR"

[[retention.tiers]]
name = "daily"
match = "always"
retain_days = 14
keep_count = 14
lock_mode = "GOVERNANCE"
storage_class = "STANDARD"

[target]
type = "filesystem"
path = "{tmp_path / "from-toml"}"
prefix = "prod/eu-central"
""",
        encoding="utf-8",
    )

    cfg = load_backup_config(config_path=toml_cfg, env={})
    assert cfg.log_format == "json"
    assert cfg.source.url == "http://fuseki.internal:3030"
    assert cfg.source.datasets == ("kb_main", "kb_aux")
    assert cfg.source.password is not None
    assert cfg.source.password.resolve().get_secret_value() == "file-secret"
    assert cfg.pipeline.compression == "zstd"
    assert cfg.pipeline.compression_level == 9
    assert cfg.retention.timezone == "Europe/Berlin"
    assert cfg.retention.min_keep_per_dataset == 2
    assert cfg.retention.tiers[0].lock_mode == "COMPLIANCE"
    assert cfg.retention.tiers[0].storage_class == "GLACIER_IR"
    assert cfg.target.prefix == "prod/eu-central"

    # Env overrides file, CLI overrides env.
    cfg_overridden = load_backup_config(
        config_path=toml_cfg,
        env={
            "PGFUSEKI_BACKUP_URL": "https://env.example:8443",
            "PGFUSEKI_BACKUP_COMPRESSION": "gzip",
            "PGFUSEKI_BACKUP_COMPRESSION_LEVEL": "5",
            "PGFUSEKI_BACKUP_PASSWORD": "env-password",
        },
        cli_overrides={
            "url": "https://cli.example:9443",
            "compression": "none",
            "target_dir": str(tmp_path / "from-cli"),
        },
    )
    assert cfg_overridden.source.url == "https://cli.example:9443"
    assert cfg_overridden.pipeline.compression == "none"
    assert cfg_overridden.target.path == tmp_path / "from-cli"
    assert cfg_overridden.source.password is not None
    assert cfg_overridden.source.password.resolve().get_secret_value() == "env-password"

    # YAML config parity check
    yaml_cfg = tmp_path / "backup.yaml"
    yaml_cfg.write_text(
        f"""
source:
  url: http://yaml-fuseki:3030
  password: env://MY_BACKUP_PW
pipeline:
  compression: zstd
  compression_level: 3
target:
  type: filesystem
  path: {tmp_path / "from-yaml"}
""",
        encoding="utf-8",
    )
    cfg_yaml = load_backup_config(config_path=yaml_cfg, env={"MY_BACKUP_PW": "from-env-ref"})
    assert cfg_yaml.source.url == "http://yaml-fuseki:3030"
    assert cfg_yaml.source.password is not None
    assert cfg_yaml.source.password.resolve({"MY_BACKUP_PW": "from-env-ref"}).get_secret_value() == "from-env-ref"


def test_config_rejects_plaintext_secrets_unknown_keys_and_bad_values(tmp_path: Path) -> None:
    bad_pw = tmp_path / "plaintext.toml"
    bad_pw.write_text('[source]\npassword = "hardcoded-password"\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="plaintext secrets in config files are rejected"):
        load_backup_config(config_path=bad_pw, env={})

    unknown_root = tmp_path / "unknown.toml"
    unknown_root.write_text('log_formatt = "json"\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="Did you mean: log_format"):
        load_backup_config(config_path=unknown_root, env={})

    bad_enc = tmp_path / "bad-enc.toml"
    bad_enc.write_text('[pipeline]\nencryption = "aes256"\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="pipeline.encryption"):
        load_backup_config(config_path=bad_enc, env={})

    bad_lvl = tmp_path / "bad-lvl.toml"
    bad_lvl.write_text('[pipeline]\ncompression = "zstd"\ncompression_level = 25\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="must be <= 19"):
        load_backup_config(config_path=bad_lvl, env={})

    bad_prefix = tmp_path / "bad-prefix.toml"
    bad_prefix.write_text('[target]\nprefix = "../escape"\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="unsafe path segment"):
        load_backup_config(config_path=bad_prefix, env={})

    bad_ds = tmp_path / "bad-ds.toml"
    bad_ds.write_text('[source]\ndatasets = ["../etc"]\n', encoding="utf-8")
    with pytest.raises(BackupConfigError, match="invalid dataset name"):
        load_backup_config(config_path=bad_ds, env={})

    # SecretValue never exposes raw secret in str/repr, and emit_log redacts secret keys.
    sv = SecretValue("super-secret-token")
    assert "super-secret-token" not in repr(sv)
    assert "super-secret-token" not in str(sv)

    # Missing env:// target fails closed.
    ref = SecretRef.parse("env://MISSING_VAR_XYZ", allow_direct=False)
    with pytest.raises(BackupConfigError, match="not set or empty"):
        ref.resolve({})


def test_emit_log_json_redacts_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    emit_log("json", "INFO", "backup.test", **{"dataset": "default", "password": "leaked", "api_token": "tok123"})
    stderr = capsys.readouterr().err.strip()
    parsed = json.loads(stderr)
    assert parsed["level"] == "INFO"
    assert parsed["event"] == "backup.test"
    assert parsed["password"] == "***"
    assert parsed["api_token"] == "***"
    assert "leaked" not in stderr
    assert "tok123" not in stderr


# ── GFS Retention Tier Classification ────────────────────────────────────────


def test_retention_tier_calendar_resolution_timezone_and_override() -> None:
    ret = RetentionConfig(timezone="UTC")

    t_year, until_year = resolve_tier(ret, datetime(2026, 1, 1, 2, 0, 0, tzinfo=UTC))
    assert t_year.name == "yearly"
    assert (until_year - datetime(2026, 1, 1, 2, 0, 0, tzinfo=UTC)).days == 365

    t_month, _ = resolve_tier(ret, datetime(2026, 6, 1, 2, 0, 0, tzinfo=UTC))
    assert t_month.name == "monthly"

    # 2026-06-07 is a Sunday
    t_week, _ = resolve_tier(ret, datetime(2026, 6, 7, 2, 0, 0, tzinfo=UTC))
    assert t_week.name == "weekly"

    # 2026-06-08 is a Monday
    t_day, _ = resolve_tier(ret, datetime(2026, 6, 8, 2, 0, 0, tzinfo=UTC))
    assert t_day.name == "daily"

    # Timezone rollover: 2026-12-31T23:30Z is 2027-01-01T00:30+01:00 in Europe/Berlin -> yearly!
    ret_berlin = RetentionConfig(timezone="Europe/Berlin")
    t_berlin, _ = resolve_tier(ret_berlin, datetime(2026, 12, 31, 23, 30, 0, tzinfo=UTC))
    assert t_berlin.name == "yearly"

    # Explicit override and unknown tier failure
    t_override, _ = resolve_tier(ret, datetime(2026, 6, 8, 2, 0, 0, tzinfo=UTC), explicit_tier="monthly")
    assert t_override.name == "monthly"

    with pytest.raises(BackupConfigError, match="Did you mean: daily"):
        resolve_tier(ret, datetime(2026, 6, 8, 2, 0, 0, tzinfo=UTC), explicit_tier="daly")

    # Custom compound quarterly tier
    ret_custom = RetentionConfig(
        tiers=(
            RetentionTier(name="quarterly", match="day_of_month=1,month=1|4|7|10", retain_days=180),
            RetentionTier(name="daily", match="always", retain_days=7),
        )
    )
    t_q, _ = resolve_tier(ret_custom, datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC))
    assert t_q.name == "quarterly"
    t_non_q, _ = resolve_tier(ret_custom, datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC))
    assert t_non_q.name == "daily"


# ── Streaming Pipeline, Dual SHA-256 & Corruption Detection ──────────────────


@pytest.mark.parametrize("compression", ["zstd", "gzip", "none"])
def test_streaming_pipeline_round_trip_and_tamper_detection(compression: Any) -> None:
    # Slice input into tiny 13-byte chunks to stress chunk-boundary line counting & streaming codecs.
    chunks = [SAMPLE_NQUADS[i : i + 13] for i in range(0, len(SAMPLE_NQUADS), 13)]
    pipe = PipelineConfig(compression=compression, compression_level=6 if compression != "none" else 0)
    encoder = StreamingBackupEncoder(pipe)
    payload = b"".join(encoder.encode(chunks))
    stats = encoder.stats

    assert stats.quad_count == 3
    assert stats.plaintext_bytes == len(SAMPLE_NQUADS)
    assert stats.payload_bytes == len(payload)

    manifest = BackupManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        dataset="default",
        created_at="2026-12-22T01:00:00Z",
        tier="daily",
        source_mode="http-stream",
        format="n-quads",
        compression=compression,
        compression_level=pipe.compression_level,
        encryption="none",
        plaintext_sha256=stats.plaintext_sha256,
        payload_sha256=stats.payload_sha256,
        plaintext_bytes=stats.plaintext_bytes,
        payload_bytes=stats.payload_bytes,
        quad_count=stats.quad_count,
        fuseki_version="6.4.0",
        retain_until="2026-12-29T01:00:00Z",
        payload_key=build_payload_key("default", datetime(2026, 12, 22, 1, 0, 0, tzinfo=UTC), "daily", compression),
    )

    # Round-trip JSON manifest serialization
    reloaded = BackupManifest.from_json_bytes(manifest.to_json_bytes())
    assert reloaded == manifest

    # Exact streaming decode + verify
    sink = io.BytesIO()
    payload_slices = [payload[i : i + 11] for i in range(0, len(payload), 11)]
    dec = decode_and_verify_stream(payload_slices, reloaded, sink=sink)
    assert sink.getvalue() == SAMPLE_NQUADS
    assert dec.plaintext_sha256 == stats.plaintext_sha256
    assert dec.payload_sha256 == stats.payload_sha256

    # Bit-flip tamper detection
    tampered = bytearray(payload)
    tampered[-1] ^= 0xFF
    with pytest.raises((IntegrityError, PipelineError)):
        decode_and_verify_stream([bytes(tampered)], reloaded)

    # Manifest plaintext SHA-256 mismatch detection
    bad_manifest = BackupManifest(**{**manifest.as_dict(), "plaintext_sha256": "f" * 64})
    with pytest.raises(IntegrityError, match="plaintext SHA-256 mismatch"):
        decode_and_verify_stream([payload], bad_manifest)


def test_manifest_and_object_key_traversal_rejected() -> None:
    with pytest.raises(ManifestError, match="unsafe"):
        sanitize_object_key("../outside.nq.zst")
    with pytest.raises(ManifestError, match="unsafe"):
        sanitize_object_key("/absolute/path.nq.zst")
    with pytest.raises(ManifestError, match="unsupported manifest schema_version"):
        BackupManifest.from_json_bytes(json.dumps({"schema_version": 99}).encode("utf-8"))


# ── Atomic Filesystem Target ─────────────────────────────────────────────────


def test_filesystem_target_atomic_write_and_cleanup_on_failure(tmp_path: Path) -> None:
    target = FilesystemBackupTarget(tmp_path / "store", prefix="env1")
    meta = PutObjectMetadata(content_type="application/zstd", tier="daily", dataset="default")

    def _failing_chunks() -> Any:
        yield b"partial-data"
        raise RuntimeError("simulated mid-stream network drop")

    with pytest.raises(RuntimeError, match="simulated mid-stream"):
        target.put_stream("env1/default/2026/12/22/test.nq.zst", _failing_chunks(), meta)

    # No partial object and no leftover `.tmp-*.part` temp files.
    dest_dir = tmp_path / "store" / "env1" / "default" / "2026" / "12" / "22"
    assert list(dest_dir.glob("*")) == []


# ── HTTP Mock Server End-to-End Backup, Verify, List & Live Restore ──────────


class _MockFusekiState:
    def __init__(self, datasets: dict[str, bytes]) -> None:
        self.datasets = dict(datasets)
        self.requests: list[tuple[str, str, str | None]] = []


def _start_mock_fuseki(state: _MockFusekiState) -> tuple[http.server.ThreadingHTTPServer, str]:
    backup_auth = "Basic " + base64.b64encode(b"backup_user:backup-pw").decode("ascii")
    admin_auth = "Basic " + base64.b64encode(b"admin:admin-pw").decode("ascii")
    rw_auth = "Basic " + base64.b64encode(b"rw_user:rw-pw").decode("ascii")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization")
            state.requests.append(("GET", self.path, auth))
            if self.path == "/$/datasets":
                if auth != admin_auth:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.dumps({"datasets": [{"ds.name": f"/{name}"} for name in state.datasets]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/$/server":
                if auth != admin_auth:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.dumps({"version": "6.4.0"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.endswith("/get"):
                if auth not in {backup_auth, admin_auth}:
                    self.send_response(403)
                    self.end_headers()
                    return
                ds = self.path.strip("/").split("/")[0]
                if ds not in state.datasets:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = state.datasets[ds]
                self.send_response(200)
                self.send_header("Content-Type", "application/n-quads")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_response(404)
            self.end_headers()

        def do_PUT(self) -> None:
            auth = self.headers.get("Authorization")
            state.requests.append(("PUT", self.path, auth))
            if self.path.endswith("/data"):
                if auth not in {rw_auth, admin_auth}:
                    self.send_response(403)
                    self.end_headers()
                    return
                ds = self.path.strip("/").split("/")[0]
                length = int(self.headers.get("Content-Length", "0"))
                state.datasets[ds] = self.rfile.read(length)
                self.send_response(200)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_http_stream_backup_verify_list_and_live_restore_guard(tmp_path: Path) -> None:
    state = _MockFusekiState(
        {
            "default": SAMPLE_NQUADS,
            "vocab": b'<http://example.org/v1> <http://www.w3.org/2000/01/rdf-schema#label> "Vocab" .\n',
        }
    )
    server, url = _start_mock_fuseki(state)
    try:
        cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="http-stream",
                url=url,
                all_datasets=True,
                username="backup_user",
                password=SecretRef("direct", "backup-pw"),
                admin_username="admin",
                admin_password=SecretRef("direct", "admin-pw"),
            ),
            pipeline=PipelineConfig(compression="zstd", compression_level=6),
            target=FilesystemTargetConfig(path=tmp_path / "backups", prefix="cluster1"),
            log_format="json",
        )

        # Back up all discovered datasets via GET /$/datasets + GET /{ds}/get using backup_user.
        results = run_backup(cfg, now=datetime(2026, 12, 22, 1, 0, 0, tzinfo=UTC))
        assert [r.dataset for r in results] == ["default", "vocab"]
        assert results[0].manifest.fuseki_version == "6.4.0"
        assert results[0].manifest.quad_count == 3
        assert results[1].manifest.quad_count == 1

        # List & verify
        entries = list_backups(cfg)
        assert len(entries) == 2
        default_entries = list_backups(cfg, dataset="default")
        assert len(default_entries) == 1
        verified = verify_backup(cfg, dataset="default")
        assert verified.stats.plaintext_bytes == len(SAMPLE_NQUADS)

        # Mutate live state then test live restore fail-closed guard.
        state.datasets["default"] = b"<http://example.org/corrupt> <http://example.org/p> <http://example.org/o> .\n"

        with pytest.raises(RestoreError, match="--allow-stale-lucene"):
            run_restore(cfg, dataset="default", mode="live", allow_stale_lucene=False)

        # Live restore succeeds when explicitly opting in with rw_user credentials.
        restored = run_restore(
            cfg,
            dataset="default",
            mode="live",
            allow_stale_lucene=True,
            live_username="rw_user",
            live_password_ref=SecretRef("direct", "rw-pw"),
        )
        assert restored.mode == "live"
        assert restored.lucene_rebuilt is False
        assert state.datasets["default"] == SAMPLE_NQUADS

        # Unauthorized backup_user fails cleanly.
        bad_cfg = BackupConfig(
            source=FusekiSourceConfig(
                mode="http-stream",
                url=url,
                datasets=("default",),
                username="backup_user",
                password=SecretRef("direct", "wrong-pw"),
            ),
            target=FilesystemTargetConfig(path=tmp_path / "backups"),
        )
        with pytest.raises(BackupSourceError, match="HTTP 403"):
            run_backup(bad_cfg)
    finally:
        server.shutdown()
        server.server_close()


def test_cli_data_backup_list_verify_and_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = _MockFusekiState({"default": SAMPLE_NQUADS})
    server, url = _start_mock_fuseki(state)
    monkeypatch.setenv("TEST_BACKUP_PW", "backup-pw")
    backup_dir = tmp_path / "cli-backups"
    try:
        # Dry-run writes nothing
        rc = main(
            [
                "data",
                "backup",
                "--url",
                url,
                "--dataset",
                "default",
                "--password-ref",
                "env://TEST_BACKUP_PW",
                "--target-dir",
                str(backup_dir),
                "--tier",
                "weekly",
                "--dry-run",
                "--json",
            ]
        )
        assert rc == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload[0]["dry_run"] is True
        assert dry_payload[0]["manifest"]["tier"] == "weekly"
        assert not backup_dir.exists()

        # Real CLI backup -> list -> verify
        rc = main(
            [
                "data",
                "backup",
                "--url",
                url,
                "--dataset",
                "default",
                "--password-ref",
                "env://TEST_BACKUP_PW",
                "--target-dir",
                str(backup_dir),
                "--json",
            ]
        )
        assert rc == 0
        backed = json.loads(capsys.readouterr().out)
        manifest_key = backed[0]["manifest_key"]
        assert manifest_key == manifest_key_for_payload(backed[0]["payload_key"])

        rc = main(["data", "list", "--target-dir", str(backup_dir), "--dataset", "default", "--json"])
        assert rc == 0
        listed = json.loads(capsys.readouterr().out)
        assert len(listed) == 1
        assert listed[0]["manifest_key"] == manifest_key

        rc = main(["data", "verify", "--target-dir", str(backup_dir), "--manifest", manifest_key, "--json"])
        assert rc == 0
        ver = json.loads(capsys.readouterr().out)
        assert ver["verified"] is True
        assert ver["quad_count"] == 3
    finally:
        server.shutdown()
        server.server_close()


def test_list_backups_empty_target_and_missing_verify_fail_closed(tmp_path: Path) -> None:
    cfg = BackupConfig(target=FilesystemTargetConfig(path=tmp_path / "empty"))
    assert list_backups(cfg) == []
    with pytest.raises(TargetError, match="no backup manifests found"):
        verify_backup(cfg, dataset="default")


def test_source_host_provenance_and_conservative_rpo_backdate(tmp_path: Path) -> None:
    cfg = load_backup_config(
        env={"PGFUSEKI_BACKUP_SOURCE_HOST": "fuseki-eu-01.prod"},
        cli_overrides={"source_host": "node-a/01", "target_dir": str(tmp_path)},
    )
    assert cfg.source.source_host == "node-a-01"

    fixed_start = datetime(2026, 12, 22, 2, 0, 0, tzinfo=UTC)
    results = run_backup(cfg, datasets=["default"], now=fixed_start, dry_run=True)
    assert len(results) == 1
    res = results[0]
    # Filename & created_at are conservatively backdated by 1 minute (01:59:00Z), include source_host and run_id.
    assert res.manifest.source_host == "node-a-01"
    assert res.manifest.started_at == "2026-12-22T02:00:00Z"
    assert res.manifest.completed_at == "2026-12-22T02:00:00Z"
    assert res.manifest.created_at == "2026-12-22T01:59:00Z"
    assert re.search(
        r"default/2026/12/22/default_node-a-01_20261222T015900Z_daily_[0-9a-f]{8}\.nq\.zst$",
        res.payload_key,
    )

    # Manifest JSON round-trip preserves provenance fields.
    reloaded = BackupManifest.from_json_bytes(res.manifest.to_json_bytes())
    assert reloaded.source_host == "node-a-01"
    assert reloaded.started_at == "2026-12-22T02:00:00Z"
    assert reloaded.completed_at == "2026-12-22T02:00:00Z"


def test_same_second_backups_get_unique_keys_and_filesystem_enforces_create_only(tmp_path: Path) -> None:
    cfg = BackupConfig(target=FilesystemTargetConfig(path=tmp_path / "bk"))
    fixed = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    r1 = run_backup(cfg, datasets=["default"], now=fixed, dry_run=True)[0]
    r2 = run_backup(cfg, datasets=["default"], now=fixed, dry_run=True)[0]
    assert r1.payload_key != r2.payload_key
    assert r1.manifest_key != r2.manifest_key

    target = FilesystemBackupTarget(tmp_path / "bk")
    meta = PutObjectMetadata(content_type="application/zstd", tier="daily", dataset="default")
    key = "default/2026/12/22/fixed.nq.zst"
    assert target.put_bytes(key, b"original-payload", meta) == 16
    with pytest.raises(TargetError, match="already exists"):
        target.put_bytes(key, b"overwrite-attempt", meta)
    assert target.get_bytes(key) == b"original-payload"
