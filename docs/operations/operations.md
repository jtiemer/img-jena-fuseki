# Operations Guide

Operating procedures for the containerized Fuseki service.

## Health Checks

The built-in `HEALTHCHECK` polls `/$/ping` every 30s (`http://127.0.0.1:3030/$/ping` by default, or
`https://127.0.0.1:${TLS_PORT:-8443}/$/ping` when `ENABLE_TLS=true`, with optional `TLS_HEALTHCHECK_CERT_PATH` /
`TLS_HEALTHCHECK_KEY_PATH` for mTLS). Unauthenticated GET returns HTTP 200 with an ISO 8601 timestamp.

```bash
curl -fsS http://localhost:3030/$/ping
```

`/$/ping` is a **liveness** probe (confirms Jetty and Fuseki are responsive). For orchestrator **readiness** probes
that also verify TDB2 dataset availability, run an authenticated lightweight `ASK {}` query with `ro_user`:

```bash
curl -fsS -u "ro_user:${RO_USER_PASSWORD}" \
  -H "Content-Type: application/sparql-query" \
  --data "ASK {}" \
  http://localhost:3030/default/query
```


## Transport Security (TLS/mTLS) & DMZ Reverse Proxy

By default `pgfuseki` serves plain HTTP (`:3030`) with Apache Shiro HTTP Basic Auth for frictionless local development.
For production HTTPS, PEM or PKCS12/JKS certificates, mutual TLS (`mTLS`), and DMZ reverse-proxy setups (Caddy, NGINX,
Kubernetes Ingress, Azure AppGW), follow the complete step-by-step walkthrough in
[TLS/HTTPS, mTLS, and DMZ Reverse-Proxy Deployment Guide](tls-and-proxy.md).
For dynamic enterprise SSO (Azure Entra ID / AWS Cognito Bearer JWTs, Azure EasyAuth, and proxy-header group-to-role
RBAC in Apache Shiro `2.2.1`), follow [Enterprise Identity Guide](enterprise-identity.md).
## Logging

All output goes to `stdout` via log4j2. Default level: `INFO`. Silence does not necessarily indicate distress.

- **Plain text** (default): human-readable `PatternLayout`.
- **Structured JSON**: set `JVM_ARGS="-Dlog.appender=ConsoleJson -XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0"` to switch to JSON output.

## Data Persistence

- TDB2 dataset: `/fuseki/data/<DATASET_NAME>` (default: `/fuseki/data/default`).
- Lucene index: `/fuseki/data/<DATASET_NAME>-lucene` (default: `/fuseki/data/default-lucene`).
- Set `-e DATASET_NAME=mygraph` (strictly `^[A-Za-z0-9][A-Za-z0-9_-]*$`) to rename the default dataset endpoint
  (`/mygraph/*`) and storage paths at boot without editing Turtle files; custom mounted `config.ttl` files may also
  use explicit `${DATASET_NAME}` placeholders.
- Default dev volume: `${CONTAINER_NAME}-dev-data` (created by `uv run pgfuseki dev create`).

Inspect volume:

```bash
docker volume inspect fuseki-dev-data
```

## Backup & Restore

Full architecture details live in [ADR-001: Backup & DR](../architecture/001-backup-and-dr.md). The external Python
backup/restore engine (`pgfuseki data backup|list|verify|restore`, also runnable standalone via
`python -m perfectly_good_fuseki.backup`) keeps cloud SDKs and credentials outside the `pgfuseki` container image.

### Streaming Backup (`http-stream` default)

Streams an MVCC-consistent N-Quads snapshot (default graph + all named graphs, zero write freeze, zero `tmpfs` usage)
from `GET /{dataset}/get` using the dedicated least-privilege `backup_user` (`backup = gsp:read`), compresses in-flight
with Python 3.14 stdlib `compression.zstd`, computes dual SHA-256 digests (`plaintext_sha256` & `payload_sha256`), and
writes both the payload and a `schema_version: 1` JSON manifest atomically:

```bash
export PGFUSEKI_BACKUP_PASSWORD="your-backup-user-password"
pgfuseki data backup --url http://127.0.0.1:3030 --dataset default --target-dir ./backups
pgfuseki data list --target-dir ./backups
pgfuseki data verify --target-dir ./backups --dataset default
```

Alternative source modes:
- `--source admin-api`: triggers `POST /$/backup/{dataset}` (writes to persistent `FUSEKI_BACKUPS` via symlink), polls
  `GET /$/tasks/{taskId}`, and re-streams into the uniform `zstd` + dual SHA-256 manifest pipeline.
- `--source offline-tdb2`: streams N-Quads offline via `tdb2.tdbdump --loc=/fuseki/data/<dataset> --stream=nquads`
  against a stopped container's volume.
- `--all-datasets`: discovers all active datasets via `GET /$/datasets` (requires `admin` credentials).

Configuration precedence is **CLI flags > `PGFUSEKI_BACKUP_*` env vars > YAML/TOML config file (`--config`)**. TOML
configs work with zero extra dependencies via Python stdlib `tomllib`; for `.yaml`/`.yml` config files, install the
optional YAML extra (`pip install 'perfectly-good-fuseki[yaml]'`, included in `uv sync --group dev`). Config
files reject plaintext passwords (use `env://VAR` or `file:///path` secret references) and unknown keys fail closed.
Unified GFS retention schedules (`retention.tiers`: `yearly` / `monthly` / `weekly` / `daily` with `match`,
`retain_days`, `keep_count`, `lock_mode`, `storage_class`) resolve automatically in `retention.timezone` or can be
overridden with `--tier <name>` / `PGFUSEKI_BACKUP_TIER`.

Each dataset backup captures its own per-dataset start timestamp right before opening the MVCC read transaction,
conservatively backdates the filename and manifest `created_at` by **1 minute** (so the RPO label never overstates
snapshot coverage), records exact `started_at`/`completed_at` in the manifest, appends a unique per-run ID, and embeds
`source_host` (default: sanitized local hostname, overridable via `source.host` / `PGFUSEKI_BACKUP_SOURCE_HOST` /
`--source-host`):
`<prefix>/<dataset>/<YYYY>/<MM>/<DD>/<dataset>_<source_host>_<YYYYMMDDTHHMMSSZ>_<tier>_<run_id>.nq.zst[.enc]`.

### AWS S3 Target with Object Lock WORM (`--target-type s3`)

Install the optional S3 dependency (`pip install 'perfectly-good-fuseki[s3]'`, already included in `uv sync --group dev`)
to stream backups directly to AWS S3 or S3-compatible endpoints (Moto, MinIO, RustFS, Garage) with strictly write-only
backup permissions (`s3:PutObject`, `s3:PutObjectTagging`, `s3:PutObjectRetention` — never `s3:DeleteObject` or
`s3:GetObject`):

```bash
export PGFUSEKI_BACKUP_PASSWORD="your-backup-user-password"
pgfuseki data backup --url http://127.0.0.1:3030 --dataset default \
  --target-type s3 --s3-bucket my-worm-backups --s3-region eu-central-1 \
  --s3-sse aws:kms --s3-kms-key-id alias/fuseki-backups
```

- Automatically switches from single-part `PutObject` to bounded-memory streaming multipart uploads when payloads exceed
  `multipart_chunk_size_mb` (default `8` MiB, minimum `5` MiB).
- Stamps every payload and companion manifest with GFS tags (`tier=<tier>&dataset=<dataset>`), `StorageClass`, optional
  SSE (`AES256` / `aws:kms`), and S3 Object Lock retention (`COMPLIANCE` or `GOVERNANCE` with `RetainUntilDate`).
- Uses standard AWS IAM/STS/IRSA/IMDS credentials by default; static keys, when required for S3-compatible endpoints,
  must be supplied via `PGFUSEKI_BACKUP_S3_*` env vars or `env://`/`file://` secret references.


### Azure Blob Storage / ADLS Gen2 Target (`--target-type azure-blob`)

Install the optional Azure extra (`pip install 'perfectly-good-fuseki[azure]'`, which bundles both `azure-storage-blob`
and `azure-identity` for Managed/Workload Identity and is included in `uv sync --group dev`)
to stream backups to Azure Blob Storage / ADLS Gen2 containers with strictly append-only creation (`overwrite=False` /
`If-None-Match: *`), bounded-memory Block Blob staging (`stage_block` + `commit_block_list`), GFS Blob Index Tags +
metadata, access tier mapping (`Hot` / `Cool` / `Cold` / `Archive`), optional CMK `encryption_scope`, and version-level
WORM immutability (`Locked` / `Unlocked`):

```bash
export AZURE_STORAGE_ACCOUNT="myfusekistorage"
export AZURE_STORAGE_KEY="your-account-key"  # or use scoped write-only SAS / Managed Identity
pgfuseki data backup --url http://127.0.0.1:3030 --dataset default \
  --target-type azure-blob --azure-container fuseki-dr-backups

# Generate Azure Storage Blob Management Policy JSON from retention.tiers:
pgfuseki data lifecycle-policy --provider azure --azure-container fuseki-dr-backups --output azure-lifecycle.json
```

### Retention Pruning & Cloud Lifecycle Policies

Both local non-WORM pruning and AWS S3 / Azure Blob Lifecycle policy generation read the same `retention.tiers` block:

```bash
# Preview and execute non-WORM local filesystem pruning (enforces min_keep_per_dataset >= 1 floor):
pgfuseki data prune --target-dir ./backups --dry-run
pgfuseki data prune --target-dir ./backups

# Generate AWS S3 PutBucketLifecycleConfiguration JSON for WORM buckets:
pgfuseki data lifecycle-policy --config backup.toml --output s3-lifecycle.json
aws s3api put-bucket-lifecycle-configuration --bucket my-worm-backups \
  --lifecycle-configuration file://s3-lifecycle.json
```

- Client-side `prune` is restricted to non-WORM `filesystem` targets and fails closed on `s3` and `azure-blob` targets.

### Client-Side Streaming AEAD Encryption

Install the optional crypto dependency (`pip install 'perfectly-good-fuseki[crypto]'`, included in `uv sync --group dev`)
for zero-knowledge in-flight chunked AES-256-GCM encryption:

- **`--encryption x25519`**: backup runner holds only the X25519 public key (`--x25519-public-key`); the private key
  stays offline and is supplied only on `verify`/`restore` via `--x25519-private-key-ref env://...` or `file://...`.
- **`--encryption aws-kms`**: backup runner calls only `kms:GenerateDataKey` (`--kms-key-id`); `kms:Decrypt` is
  restricted to the break-glass restore role.
- Encrypted payloads use `.enc` suffixes and record wrapped DEK metadata in `encryption_metadata` while preserving
  full backward compatibility with `schema_version: 1` unencrypted manifests.

### Atomic Cold Restore (Default & Recommended)

Verifies both `payload_sha256` and `plaintext_sha256` before touching live data, bulk-loads into a clean staging
directory via `tdb2.tdbloader`, rebuilds the Apache Lucene fulltext index via `jena.textindexer`, and atomically swaps
the dataset and Lucene index directories (with rollback on failure):

```bash
pgfuseki data restore --mode cold --target-dir ./backups --dataset default \
  --volume fuseki-dev-data --container fuseki-dev --image pgfuseki:<tag>
# Or against the local dev container directly:
pgfuseki data restore --mode cold --target-dir ./backups --dev
```

- **Cold-restore disk headroom**: cold restore stages the verified uncompressed N-Quads in a private `0700`/`0600`
  host temporary directory (`TMPDIR`) and builds a fresh TDB2 + Lucene staging directory on `/fuseki/data` alongside
  the existing live dataset before swapping. Plan for roughly **2×–3× the dataset's on-disk size** in free space across
  `TMPDIR` and `/fuseki/data` during recovery.

### Opt-In Live Restore (`--mode live`)

Streams verified N-Quads via `PUT /{dataset}/data` (`rw_user` or `admin`). Because Jena's `TextDataset` does **not**
clear or deduplicate Lucene documents on bulk `PUT`, `--mode live` fails closed unless `--allow-stale-lucene` is passed
explicitly (run offline `jena.textindexer` afterward if Lucene is enabled).

### Full-Service DR Checklist

RDF snapshots cover dataset quads only. For complete service recovery onto a clean host or cluster, also version and
protect:

1. **Service configuration**: custom `config/config.ttl` (assembler, datasets, Lucene entity map) and `config/jetty.xml`
   (if overridden).
2. **Identity & RBAC**: custom `config/shiro.ini` password hashes and/or enterprise IdP role-mapping env vars
   (`AUTH_MODE`, `JWT_*`, `AUTH_ROLE_MAP_*`).
3. **Cryptographic material**: TLS/mTLS keystores/PEMs and offline **X25519 private keys** (or KMS decrypt IAM role
   access) required to decrypt client-side encrypted backups.
4. **Pinned runtime artifact**: the exact `ghcr.io/jtiemer/pgfuseki:<version>@sha256:...` digest deployed in production.

## Upgrades & Rollback Policy

- **In-place upgrades (patch and compatible minor releases)**: stop the running `pgfuseki` container cleanly (so
  TDB2 releases `tdb.lock` and flushes its journal), update the container image tag/digest, and start the new image
  against the same persistent `/fuseki/data` volume. Release builds are gated by an automated persistent-volume upgrade
  compatibility test (`tests/integration/test_upgrade_compat.py`, runnable locally via
  `PGFUSEKI_RUN_UPGRADE_TEST=true pytest -m upgrade -v`) that seeds data with the previous released image and verifies
  SPARQL, Lucene fulltext search, Shiro RBAC, and streaming backups after upgrading.
- **When backup + cold restore is required**:
  - **Downgrades** to an older `pgfuseki` / Apache Jena / Lucene version: never mount an upgraded `/fuseki/data`
    volume onto an older release in place — Lucene codec versions and TDB2 internals are not backward-compatible.
    Always take a pre-upgrade `pgfuseki data backup`, and roll back by restoring onto a fresh `/fuseki/data` volume
    with `pgfuseki data restore --mode cold`.
  - **Major Apache Jena or Lucene format changes**: take a verified `pgfuseki data backup` before upgrading and use
    `pgfuseki data restore --mode cold` into a clean volume if release notes indicate an incompatible index or store
    format change.

## Authentication & Authorization

`config/shiro.ini` defines users, roles, and URL rules:

| Path | Access |
|---|---|
| `/$/ping` | Anonymous |
| `/$/**` (including `/$/server`, `/$/datasets`, `/$/stats`, `/$/backup/*`) | HTTP Basic Auth (`admin` role) |
| `/*/query`, `/*/shacl` | HTTP Basic Auth (`read`, `write`, or `admin` role) |
| `/*/get` | HTTP Basic Auth (`backup`, `read`, `write`, or `admin` role) |
| `/*/update`, `/*/data` | HTTP Basic Auth (`write` or `admin` role) |
| `/**` | HTTP Basic Auth (`admin` role) |

Default users:

| User | Password | Role |
|---|---|---|
| `admin` | `change-me` | Full access (`*`: server admin + dataset read/write) |
| `rw_user` | `change-me` | Dataset read/write (`sparql:query`, `sparql:update`, `gsp:read`, `gsp:write`, `shacl:validate`) |
| `ro_user` | `change-me` | Dataset read-only (`sparql:query`, `gsp:read`, `shacl:validate`) |
| `backup_user` | `change-me` | Dedicated backup export (`gsp:read` on `/*/get` only) |

**Fail-closed startup guard**: the container refuses to start if `shiro.ini` still contains the shipped development
hashes (`change-me`). For local development only, opt in explicitly with `-e ALLOW_DEFAULT_CREDENTIALS=true`.

**Production**: mount a custom `shiro.ini` with unique salted password hashes at `/fuseki/config/shiro.ini:ro`, or
configure dynamic enterprise SSO via [Enterprise Identity Guide](enterprise-identity.md). Generate salted Shiro
`PasswordMatcher` hashes using either:

- **Argon2id (recommended, Shiro 2 CLI hasher)**: `java -jar shiro-tools-hasher-<version>-cli.jar -p` (outputs
  `"$shiro2$argon2id$..."`).
- **Salted 500,000-iteration SHA-256 (repo dev CLI or stdlib Python)**:
  ```bash
  uv run pgfuseki auth hash-password --user admin --roles admin
  ```
  Or with standalone stdlib Python (no repo checkout required):
  ```bash
  python3 -c 'import base64, getpass, hashlib, os
  salt = os.urandom(16)
  h = hashlib.sha256(salt + getpass.getpass().encode()).digest()
  for _ in range(499999): h = hashlib.sha256(h).digest()
  print(f"\"$shiro1$SHA-256$500000${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}\"")'
  ```

Wrap `$shiro1$` / `$shiro2$` hashes in double quotes inside `[users]`.

## Apache Jena CLI Tools

The image includes Jena CLI tools at `JENA_HOME=/fuseki/app/jena-cli` (on `PATH`):
`tdb2.tdbloader`, `tdb2.tdbquery`, `tdb2.tdbcompact`, `tdb2.tdbbackup`, `tdb2.tdbdump`, `tdb2.xloader`.

### Bulk loading

Bypass HTTP endpoints for high-performance loading of large datasets (automatically stops/restarts the dev container to
respect TDB2's exclusive JVM lock):

```bash
uv run pgfuseki data load /path/to/dataset.nt
```

Or invoke directly offline against a stopped container's volume:

```bash
docker run --rm --entrypoint tdb2.tdbloader \
  -v fuseki-dev-data:/fuseki/data \
  -v /path/to/dataset.nt:/import/dataset.nt:ro \
  pgfuseki:<tag> --loc=/fuseki/data/default /import/dataset.nt
```

### Database compaction

Reclaim disk space after deletions (offline via the dev CLI, or online via `POST /$/compact/default` as `admin`):

```bash
uv run pgfuseki data compact
```

### Offline query

Query the TDB2 store directly (server must be stopped — TDB2 does not support concurrent JVM access):

```bash
uv run pgfuseki data query "SELECT * WHERE { ?s ?p ?o } LIMIT 10"
```

## Hardening

### Non-Privileged User

Runs as `fuseki` (UID 10001, GID 10001). Kubernetes Pod security context:

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
```

### Read-Only Root Filesystem

Compatible with `--read-only`. Required writable paths:

| Path | Mount | Purpose |
|---|---|---|
| `/fuseki/data` | Persistent volume | TDB2 database and Lucene index |
| `/fuseki/run` | `tmpfs` (mode 1777) | Runtime state, Shiro symlink |
| `/tmp` | `tmpfs` (mode 1777) | JVM temporary files |

Example:

```bash
docker run -d \
  --name fuseki \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -v fuseki-dev-data:/fuseki/data \
  -v /path/to/config:/fuseki/config:ro \
  -p 3030:3030 \
  pgfuseki:<tag>
```

## Capacity Planning

| Scale | Triples | Disk | Notes |
|---|---|---|---|
| Small | <10K | <100 MB | Default `JVM_ARGS` sufficient |
| Medium | ~1M | ~1 GB | Monitor heap usage |
| Large | >10M | >10 GB | Increase `-Xmx`, consider compaction schedule |

JVM memory defaults are container-aware: `-XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0` (automatically
scaling to the container's cgroup memory limit while leaving 25% headroom for TDB2 memory-mapped buffers, Lucene, and
JVM metaspace; override via `JVM_ARGS` or adjust the container's `--memory` limit).
