# ADR-001: Backup, Restore, and Disaster Recovery Architecture

- **Status**: Implemented (Spike [#139](https://github.com/jtiemer/perfectly-good-fuseki/issues/139), Epic [#9](https://github.com/jtiemer/perfectly-good-fuseki/issues/9))
- **Date**: 2026-12-22
- **Target Runtime**: `pgfuseki` (`v0.2.0+`, Apache Jena Fuseki `6.4.0`, TDB2 + embedded Lucene, Python `>=3.14`)

---

## Context

`pgfuseki` runs as a hardened, minimal (~171 MB), `--read-only`, non-root (`10001:10001`) container image serving
Apache Jena Fuseki backed by TDB2 and an embedded Apache Lucene (`jena-text`) fulltext index.

Enterprise disaster recovery requires:
1. **Transactional consistency without write downtime** (no ad-hoc write-freeze hacks).
2. **Ransomware / crypto-trojan immunity** (compromise of Fuseki or the backup runner must not allow deleting or
   overwriting historical backups).
3. **Zero data leakage & least privilege** (no cloud SDKs or cloud credentials inside the Fuseki runtime container;
   backups stream in-flight without staging, and cold restores write verified N-Quads only to a private `0700`/`0600`
   host temporary directory before bulk-loading into TDB2).
4. **Dataset-scoped backups and deterministic restores** (including guaranteed Lucene index consistency).
5. **High configurability** (declarative schema + env/CLI overrides for both local dev and cloud CronJob/sidecar
   templates) and **100% open-source local/CI cloud emulation** (zero accounts or vendor tokens required).

---

## Empirical Spike Findings (`pgfuseki:0.2.0` + `motoserver/moto`)

All assumptions were verified empirically against `localhost/pgfuseki:0.2.0-test` (Fuseki `6.4.0`) and
`docker.io/motoserver/moto:latest`:

### 1. Live MVCC Quad Streaming (`GET /{dataset}/get`)
- `GET /default` returns `400 No endpoint for request` because `config/config.ttl` mounts explicit named endpoints
  (`/get`, `/data`, `/query`, `/update`, `/shacl`).
- **`GET /{dataset}/get` with `Accept: application/n-quads`** returns `200 OK` (`Content-Type: application/n-quads`)
  for any principal holding `gsp:read` — specifically our dedicated least-privilege **`backup_user`** (`backup =
  gsp:read` in `config/shiro.ini`, strictly scoped to `/*/get` with `403` on `/query`, `/shacl`, `/update`, `/data`,
  and `/$/**`, keeping backup credential rotation and audit logs decoupled from `ro_user`).
- Streams **both the default graph and all named graphs** inside a single TDB2 MVCC `TxnType.READ` transaction.
  Concurrent SPARQL writes continue without blocking and never contaminate the in-flight snapshot.
- `GET /$/datasets` (`admin` role) enumerates active datasets (`{"datasets": [{"ds.name": "/default", ...}]}`) for
  optional `--all-datasets` orchestration.

### 2. Live Restore Caveat (`PUT /{dataset}/data`) — **Critical Lucene Finding**
- `PUT /default/data` (`Content-Type: application/n-quads`) succeeds (`200 OK`) for `rw_user` and `admin` (`403` for
  `ro_user`) and atomically replaces the TDB2 quads.
- **However, Jena `TextDataset` (`jena-text`) does NOT purge Lucene documents on bulk `PUT` clear:**
  - Deleted/drifted triples remained searchable via `text:query` even after removal from TDB2.
  - Re-imported triples produced **duplicate Lucene hits** (3× duplicates after repeated `PUT`s).
- **Decision**:
  - **`--mode cold`** (offline `tdb2.tdbloader` into a clean staging directory + `jena.textindexer` full rebuild +
    atomic swap) is the **default and only mode guaranteed to produce a 100% consistent TDB2 + Lucene state**.
  - **`--mode live`** (`PUT /{dataset}/data`) is supported only as an explicit convenience for small/medium datasets
    without Lucene (or with an explicit `--allow-stale-lucene` opt-in warning operators to run `jena.textindexer`
    afterward).

### 3. Native `POST /$/backup/{dataset}` & `tmpfs` OOM Hazard
- `POST /$/backup/default` (`admin` role) executes asynchronously, tracks completion via `GET /$/tasks/{taskId}`, and
  writes `-rw------- fuseki:fuseki default_<timestamp>.nq.gz` to `$FUSEKI_BASE/backups/`.
- Because `FUSEKI_BASE` defaults to `/fuseki/run` (ephemeral RAM `tmpfs`), large datasets would OOM-kill Fuseki unless
  redirected.
- **Decision**: Add `FUSEKI_BACKUPS` (default `/fuseki/data/backups`, overridable to a dedicated volume such as
  `/fuseki/backups`) in `entrypoint.sh` and symlink `$FUSEKI_BASE/backups -> $FUSEKI_BACKUPS`. This makes native
  `admin-api` backups safe on `--read-only` rootfs for operators using block PVCs/NFS, while `http-stream` remains the
  recommended default for cloud blob storage.

### 4. Incremental Backups on TDB2
- TDB2 does **not** provide a portable incremental WAL/changelog format; its B+Tree/NodeTable files are rewritten on
  `tdb2.tdbcompact`, and all official export tools (`GET /{dataset}/get`, `POST /$/backup/{dataset}`, `tdb2.tdbbackup`)
  emit full point-in-time N-Quads.
- **Decision**: Use full per-dataset `.nq.zst` snapshots compressed in-flight with Python 3.14 stdlib
  `compression.zstd`. RDF N-Quads compresses 10×–25× due to IRI repetition, every backup is self-contained (zero
  fragile restore chains), and WORM retention + cloud lifecycle expiry work directly per object. Content-defined chunk
  deduplication (e.g., sorted N-Quads into `restic`) can be evaluated later only if graphs exceed tens of GBs.

### 5. AWS S3 WORM Emulation with `motoserver/moto`
- LocalStack's current free tier requires a vendor account and auth token in CI.
- **`motoserver/moto` (Apache-2.0)** requires **zero accounts or tokens**, supports S3 buckets with
  `x-amz-bucket-object-lock-enabled: true`, Versioning, `COMPLIANCE` mode `RetainUntilDate`, object tags
  (`tier=daily&dataset=default`), and **genuinely rejects `DELETE` on locked object versions with `403 AccessDenied`**.
- Python 3.14 stdlib `compression.zstd` round-tripped compressed N-Quads through Moto S3 with exact SHA-256 fidelity.

---

## Architecture Decisions

### 1. External Backup Runner (Keep `pgfuseki` Lean & Credential-Free)
- Cloud SDKs (`boto3`, `azure-storage-blob`, `azure-identity`), backup orchestration, and cloud credentials **never** live inside the
  `pgfuseki` container image.
- The backup/restore engine ships as a modular Python runner usable both locally (`pgf data backup|restore`) and in
  standalone production CronJob/sidecar templates ([#91](https://github.com/jtiemer/perfectly-good-fuseki/issues/91)), receiving minimal credentials injected at startup from the
  orchestrator's secret store / IAM Workload Identity.
- Writing to a locally mounted volume uses the exact same `http-stream` pipeline with `target: filesystem` — no
  custom Java Fuseki plugins to maintain across Apache Jena upgrades.
- **Anti-pattern explicitly rejected**: FUSE-mounting S3/Azure Blob (`s3fs`, `blobfuse2`) directly into the Fuseki
  container breaks ransomware isolation (exposes cloud credentials/delete permissions inside the DB pod, cannot set
  Object Lock `RetainUntilDate` or tier tags, stages temp files locally, and violates non-privileged container
  hardening).

### 2. Streaming Pipeline & Manifest Format
```text
Source (http-stream | admin-api | offline-tdb2)
  -> Transform: Compress (zstd via stdlib compression.zstd, level 1-19 | gzip | none)
  -> Transform: Encrypt (none | x25519 hybrid | aws-kms encrypt-only streaming AEAD)
  -> Integrity: Dual SHA-256 (plaintext N-Quads + stored payload) + quad count
  -> Target(s): Pluggable BackupTarget adapter (filesystem | s3 | azure-blob)
```

Every backup writes a companion JSON manifest (`<backup-key>.manifest.json`):
```json
{
  "schema_version": 1,
  "dataset": "default",
  "created_at": "2026-12-22T01:00:00Z",
  "tier": "daily",
  "source_mode": "http-stream",
  "format": "n-quads",
  "compression": "zstd",
  "compression_level": 6,
  "encryption": "none",
  "plaintext_sha256": "...",
  "payload_sha256": "...",
  "plaintext_bytes": 123456,
  "payload_bytes": 12345,
  "quad_count": 1000,
  "fuseki_version": "6.4.0",
  "retain_until": "2026-12-29T01:00:00Z",
  "source_host": "fuseki-eu-01",
  "started_at": "2026-12-22T01:01:00Z",
  "completed_at": "2026-12-22T01:01:12Z"
}
```
The manifest and transform stages support optional client-side AEAD encryption (`x25519` and `aws-kms`) with full
`schema_version: 1` compatibility.

### 3. Ransomware-Safe Tiered Retention (GFS)
- **Split responsibility (never grant `DeleteObject` to the backup runner on cloud WORM buckets)**:
  - The backup runner holds **append-only / write-only** permissions (`s3:PutObject`, `s3:PutObjectTagging`,
    `s3:PutObjectRetention`).
  - On upload, the runner computes the GFS tier (`daily` / `weekly` / `monthly` / `yearly`) from config and stamps
    both the S3 Object Lock `RetainUntilDate` (`COMPLIANCE` or `GOVERNANCE`) and object tags (`tier=<tier>`).
  - **S3 Lifecycle Rules** automatically expire unlocked versions after retention elapses.
  - Client-side `prune` exists strictly as an explicit opt-in command for non-WORM targets (e.g., local filesystem).
- Alongside optional client-side AEAD encryption (`x25519` or `aws-kms`), production S3 and Azure Blob buckets should
  enforce **TLS in transit**, **server-side encryption** (`SSE-S3`/`SSE-KMS` or Azure CMK), and restrict read/decrypt
  permissions strictly to the break-glass restore role.

### 4. Dataset-Scoped Restore Modes
- **`--mode cold` (default & recommended)**:
  1. Download payload + manifest from target (`s3`, `azure-blob`, or `filesystem`).
  2. Verify `payload_sha256`, decrypt (when enabled), decompress (`zstd`/`gzip`), verify `plaintext_sha256` while
     writing to a private `0700`/`0600` host temporary staging file.
  3. Load into a clean staging directory on the target volume via offline `tdb2.tdbloader` (stopped container or fresh
     volume).
  4. Rebuild Lucene deterministically via `jena.textindexer --desc=...`.
  5. Atomically swap staging directory into `/fuseki/data/<dataset>` + `/fuseki/data/<dataset>-lucene`.
- **`--mode live` (opt-in convenience)**:
  - Streams N-Quads via `PUT /{dataset}/data` (`Content-Type: application/n-quads`). Requires `--allow-stale-lucene`
    when targeting a Lucene-indexed dataset, with clear guidance to run `jena.textindexer` afterward.

### 5. Declarative Configuration Surface (Fail-Closed)
Precedence: **CLI flags > `PGFUSEKI_BACKUP_*` env vars > YAML/TOML config file**.
- Validated strictly into typed dataclasses (unknown keys or invalid retention/encryption/target values fail closed).
- Secrets referenced via `env://`, `file://`, or cloud secret managers — never passed as raw CLI arguments or logged.
- Emits structured single-line JSON logs matching `ConsoleJson`.

---
## Implemented Scope (Epic [#9](https://github.com/jtiemer/perfectly-good-fuseki/issues/9))

1. **[#140](https://github.com/jtiemer/perfectly-good-fuseki/issues/140)** — `FUSEKI_BACKUPS` symlink (`entrypoint.sh`) & dedicated `backup_user` role (`config/shiro.ini`). *(Done)*
2. **[#141](https://github.com/jtiemer/perfectly-good-fuseki/issues/141)** — Core streaming `zstd` backup/restore engine, dual SHA-256 manifests, `filesystem` target, atomic `--mode cold` (`tdb2.tdbloader` + `jena.textindexer`) & opt-in `--mode live`. *(Done)*
3. **[#142](https://github.com/jtiemer/perfectly-good-fuseki/issues/142)** — Write-only AWS S3 target (Object Lock WORM, GFS tags, SSE/KMS, multipart) + pinned `motoserver/moto` DR drill. *(Done)*
4. **[#33](https://github.com/jtiemer/perfectly-good-fuseki/issues/33)** — Non-WORM `data prune` (`min_keep_per_dataset >= 1`) + AWS S3 & Azure Blob lifecycle policy JSON (`data lifecycle-policy`). *(Done)*
5. **[#143](https://github.com/jtiemer/perfectly-good-fuseki/issues/143)** — In-flight client-side AEAD encryption (`x25519` hybrid & `aws-kms` encrypt-only) + Moto S3+KMS zero-plaintext drill. *(Done)*
6. **[#34](https://github.com/jtiemer/perfectly-good-fuseki/issues/34)** — Write-only Azure Blob / ADLS Gen2 target (append-only Block Blob streaming, Blob Index Tags, access tiers, WORM immutability) + pinned `azurite` DR drill. *(Done)*

Follow-on multi-cloud operator presets (DigitalOcean Spaces, R2, B2, Hetzner, Scaleway) are tracked in [#153](https://github.com/jtiemer/perfectly-good-fuseki/issues/153).
