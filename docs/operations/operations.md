# Operations Guide

Operating procedures for the containerized Fuseki service.

## Health Checks

The image defines a built-in `HEALTHCHECK` polling `http://127.0.0.1:3030/$/ping` every 30s (`--timeout=5s`,
`--start-period=30s`, `--retries=3`). Unauthenticated GET to `/$/ping` returns HTTP 200 with an ISO 8601 timestamp.
Suitable for liveness/readiness probes, and for settling disputes about whether the container is merely resting.

```bash
curl -fsS http://localhost:3030/$/ping
```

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

### Transaction-safe backup (CLI tools)

The container bundles `tdb2.tdbbackup`. Stop the server first (TDB2 forbids concurrent JVM access):

```bash
uv run pgfuseki dev stop
docker run --rm --entrypoint tdb2.tdbbackup -v fuseki-dev-data:/fuseki/data pgfuseki:<tag> \
  --loc=/fuseki/data/default
```

This generates a `.nq.gz` dump file inside `/fuseki/data/default/backups/`. Automated transaction-safe backup and
restore tooling is tracked in issues `#31` and `#32`.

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

**Production**: mount a custom `shiro.ini` with unique salted password hashes at `/fuseki/config/shiro.ini:ro` (for
enterprise SSO via Azure AD / Entra ID OIDC/SAML, see issue `#29`). Generate salted Shiro `PasswordMatcher` hashes
using either:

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
