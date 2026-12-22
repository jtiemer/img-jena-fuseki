# Architectural Overview

Design, technology stack, and component integration of the containerized Apache Jena/Fuseki service—a thoroughly
respectable, fully accounted-for arrangement.

## Technology Stack

- **Runtime Base**: Multi-arch digest-pinned `alpine:3.25` with a custom minimal JRE built via `jlink`/`jdeps` from
  multi-arch digest-pinned `eclipse-temurin:25-jdk-alpine` (kept current via Dependabot `docker` PRs).
- **Database Engine**: Apache Jena / Fuseki (TDB2 storage) with bundled Jena CLI tools.
- **Search Engine**: Apache Lucene (integrated via `jena-text`).
- **Transport & Auth**: Optional Jetty 12 TLS/mTLS (`:8443`, PEM & PKCS12/JKS), optional `ForwardedRequestCustomizer`,
  and Apache Shiro `2.2.1` (default 4-role HTTP Basic Auth + compiled `pgfuseki-shiro-auth.jar` for OIDC/JWT &
  proxy-header RBAC).
- **Logging**: log4j2 (`Console` plain text and `ConsoleJson` single-line JSON).
- **CI/CD**: GitHub Actions (SHA-pinned) with Dependabot and weekly Jena/OSV checks.

## Multi-Stage Build

### Stage 1: Builder (`eclipse-temurin:25-jdk-alpine`)

1. Optionally installs any valid PEM corporate CA certificates from `certs/` into the Stage 1 OS trust store and the
   custom JRE `cacerts`.
2. Downloads and extracts the pinned Apache Jena Fuseki and Jena CLI tools (`fuseki-versions.env` / `Dockerfile`
   defaults, downloading from `downloads.apache.org` with automatic `archive.apache.org` fallback and verifying
   against repo-pinned SHA-512 checksums).
3. Prunes Windows scripts (`*.bat`, `*.cmd`, `*.exe`).
4. Compiles `src/shiro-auth` into `/fuseki/app/pgfuseki-shiro-auth.jar` against Fuseki's bundled Shiro/Servlet/Gson
   classes (zero external JAR dependencies).
5. Runs `jdeps` against all JARs and assembles `/custom-jre` via `jlink` (`--strip-debug`, `--no-man-pages`,
   `--no-header-files`, `--compress=zip-6`).

### Stage 2: Runtime (`alpine:3.25`)

1. Propagates optional corporate CA certs and installs minimal utilities (`ca-certificates`, `tzdata`, `bash`, `curl`,
   `openssl`).
2. Creates non-privileged user `fuseki` (`10001:10001`).
3. Copies `/custom-jre`, Fuseki + `pgfuseki-shiro-auth.jar`, Jena CLI tools, `entrypoint.sh`, and default configs.
4. Exposes `3030` (HTTP) and `8443` (optional HTTPS), stamps OCI labels, and declares a TLS/mTLS-aware `HEALTHCHECK`
   against `/$/ping`.
## Security Model

- **Unprivileged Execution**: Runs as user `fuseki` (UID 10001, GID 10001). No root access in the runtime container.
- **Read-Only Root Filesystem**: Compatible with `--read-only`. Writable paths:
    - `/fuseki/data` — persistent database volume.
    - `/fuseki/run` — ephemeral `tmpfs` for runtime state and Shiro symlink.
    - `/tmp` — ephemeral `tmpfs` for JVM temporary allocations.
- **Multi-Stage Isolation**: Build tools (`tar`, `binutils`, `findutils`, full JDK) remain in Stage 1. The runtime
  image contains only the custom JRE, Fuseki, Jena CLI binaries, and minimal runtime utilities.
- **CVE Scanning**: Trivy scans the built image in CI (CRITICAL/HIGH, unfixed ignored). Alpine packages upgraded in
  both stages.

## HTTP API Endpoints

Exposed on port `3030` (default HTTP) or `8443` (`ENABLE_TLS=true`, closing `:3030`):
| Endpoint | Auth | Description |
|---|---|---|
| `/<dataset>/query` | Basic Auth (`admin`, `rw_user`, `ro_user`) | SPARQL 1.1 Query |
| `/<dataset>/update` | Basic Auth (`admin`, `rw_user`) | SPARQL 1.1 Update |
| `/<dataset>/shacl` | Basic Auth (`admin`, `rw_user`, `ro_user`) | SHACL Validation |
| `/<dataset>/get` | Basic Auth (`admin`, `rw_user`, `ro_user`, `backup_user`) | Graph Store Protocol (read-only / MVCC N-Quads export) |
| `/<dataset>/data` | Basic Auth (`admin`, `rw_user`) | Graph Store Protocol (read/write) |
| `/$/ping` | None | Health check (returns ISO 8601 timestamp; confirms vital signs) |
| `/$/server` | Basic Auth (`admin`) | Server status and dataset metadata (`/$/**` restricted to `admin`) |

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `FUSEKI_CONFIG_DIR` | `/fuseki/config` | Directory containing `config.ttl`, `shiro.ini`, `log4j2.xml` |
| `FUSEKI_DATA` | `/fuseki/data` | Persistent database directory |
| `FUSEKI_BACKUPS` | `/fuseki/data/backups` | Persistent directory symlinked to `$FUSEKI_BASE/backups` for `/$/backup/{dataset}` (avoids `tmpfs` OOM; mountable as a dedicated backup volume) |
| `FUSEKI_RUN` | `/fuseki/run` | Transient runtime state directory |
| `DATASET_NAME` | `default` | Dataset endpoint & storage directory name (strictly `^[A-Za-z0-9][A-Za-z0-9_-]*$`; rendered into `$FUSEKI_RUN/config.ttl` for `--read-only` compatibility) |
| `FUSEKI_HOME` | `/fuseki/app` | Fuseki binaries directory |
| `FUSEKI_BASE` | Value of `FUSEKI_RUN` | Configuration and runtime base directory |
| `JENA_HOME` | `/fuseki/app/jena-cli` | Apache Jena CLI tools directory |
| `JAVA_HOME` | `/custom-jre` | Custom minimal JRE path |
| `REQUIRE_LUCENE` | `true` | Enforce Lucene index configuration on startup |
| `ALLOW_DEFAULT_CREDENTIALS` | `false` | Opt-in flag allowing the shipped dev `change-me` credentials (never enable in production) |
| `LOGGING` | `-Dlog4j.configurationFile=...log4j2.xml` | JVM logging flags |
| `JVM_ARGS` | `-XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0` | Container-aware JVM heap flags (scales to cgroup memory limit) |
| `SSL_CERT_FILE` | `/etc/ssl/certs/ca-certificates.crt` | CA certificates trust bundle |
| `ENABLE_TLS`, `TLS_*`, `TRUST_PROXY_HEADERS` | `false` | Optional native Jetty TLS/mTLS & reverse-proxy headers — see [tls-and-proxy.md](../operations/tls-and-proxy.md) |
| `AUTH_MODE`, `JWT_*`, `PROXY_*`, `AUTH_ROLE_MAP_*` | `basic` | Optional Shiro `2.2.1` OIDC/JWT or proxy-header SSO — see [enterprise-identity.md](../operations/enterprise-identity.md) |

## Configuration Defaults

Defined in `config/config.ttl`:

- Service named `default` with query, update, shacl, and GSP endpoints.
- Lucene fulltext indexing:
    - `rdfs:label`, `skos:prefLabel`, `skos:altLabel` → field `text`.
    - `rdfs:comment`, `skos:definition` → field `text_long`.
- TDB2 data: `/fuseki/data/default`. Lucene index: `/fuseki/data/default-lucene`.

## Architecture Decision Records (ADRs)

| ADR | Topic | Status |
|---|---|---|
| [ADR-001](001-backup-and-dr.md) | Backup, Restore, and Disaster Recovery Architecture | Implemented |
| [ADR-002](002-tls-and-identity.md) | Transport Security (TLS/mTLS), DMZ Reverse-Proxy Topology, and Enterprise Identity | Implemented |
