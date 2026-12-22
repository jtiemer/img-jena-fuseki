# Features

Implemented capabilities of `pgfuseki`. Open backlog and planned work live in
[GitHub Issues](https://github.com/jtiemer/perfectly-good-fuseki/issues).

## Runtime & Container Hardening

| Feature | Details | Reference |
|---|---|---|
| Minimal custom JRE | Multi-stage `alpine:3.25` + `eclipse-temurin:25-jdk-alpine` (`jlink`/`jdeps`), multi-arch digest-pinned (`linux/amd64`, `linux/arm64`) | [overview.md](architecture/overview.md) |
| Non-root & `--read-only` | Runs as UID/GID `10001:10001`; writable paths limited to `/fuseki/data` (volume), `/fuseki/run` (`tmpfs`), `/tmp` (`tmpfs`) | [operations.md](operations/operations.md#hardening) |
| Deterministic Jena/Fuseki pin | SHA-512 verified tarballs (`fuseki-versions.env`, `archive.apache.org` fallback) + weekly OSV.dev advisory checks (`pgf jena check\|bump`) | [guide.md](development/guide.md#pinned-jena--fuseki-updates--advisories) |
| Corporate CA injection | Drop `.crt` PEM files in `certs/` before build -> injected into Stage 1 OS, custom JRE `cacerts`, and Stage 2 OS | [overview.md](architecture/overview.md#multi-stage-build) |
| Container-aware JVM & healthcheck | `InitialRAMPercentage=25.0`, `MaxRAMPercentage=75.0`; `HEALTHCHECK` probes `/$/ping` over HTTP or HTTPS/mTLS | [operations.md](operations/operations.md#health-checks) |
| Dynamic `DATASET_NAME` | Strict allowlist (`^[A-Za-z0-9][A-Za-z0-9_-]*$`) rendered into `/fuseki/run/config.ttl` at boot (`--read-only` safe) | [operations.md](operations/operations.md#data-persistence) |
| Supply-chain attestations | Immutable GHCR SemVer tags, signed SLSA provenance, CycloneDX SBOMs (`actions/attest-sbom`), Trivy CVE & Gitleaks scans | [SECURITY.md](../SECURITY.md) |

## RDF, Search & CLI

| Feature | Details | Reference |
|---|---|---|
| TDB2 + embedded Lucene | Persistent TDB2 store + `jena-text` indexing `rdfs:label`, `skos:prefLabel`, `skos:altLabel` (`text`) and `rdfs:comment`, `skos:definition` (`text_long`) | [overview.md](architecture/overview.md#configuration-defaults) |
| SPARQL 1.1, GSP, SHACL | `/<ds>/query`, `/<ds>/update`, `/<ds>/get` (GSP read), `/<ds>/data` (GSP read/write), `/<ds>/shacl`, `/$/ping`, `/$/**` | [overview.md](architecture/overview.md#http-api-endpoints) |
| Bundled Jena CLI tools | `tdb2.tdbloader`, `tdb2.tdbquery`, `tdb2.tdbcompact`, `tdb2.tdbbackup`, `tdb2.tdbdump`, `tdb2.xloader` + lock-safe `pgf data query\|load\|compact` | [operations.md](operations/operations.md#apache-jena-cli-tools) |
| Structured JSON logging | log4j2 `Console` (default) and single-line `ConsoleJson` (JSON-encoded Java stack traces) | [operations.md](operations/operations.md#logging) |

## Transport Security & DMZ Proxies

| Feature | Details | Reference |
|---|---|---|
| Zero-magic default | Plain HTTP (`:3030`) + Shiro HTTP Basic Auth + `default` dataset unless explicitly configured | [tls-and-proxy.md](operations/tls-and-proxy.md) |
| Native Jetty 12 TLS (`:8443`) | Opt-in `ENABLE_TLS=true` (TLS 1.2/1.3 only, closes `:3030`); supports **both** PKCS12/JKS and PEM (`tls.crt` + `tls.key` via `openssl` on `tmpfs`) | [ADR-002](architecture/002-tls-and-identity.md), [tls-and-proxy.md](operations/tls-and-proxy.md) |
| Mutual TLS (`mTLS`) | `TLS_CLIENT_AUTH=none\|want\|need` with PEM CA (`TLS_CLIENT_CA_PATH`) or PKCS12/JKS truststore + mTLS `HEALTHCHECK` cert support | [tls-and-proxy.md](operations/tls-and-proxy.md#mode-c-dmz-end-to-end-tls--mutual-tls-mtls) |
| DMZ Reverse-Proxy support | Opt-in `TRUST_PROXY_HEADERS=true` (`ForwardedRequestCustomizer`) + custom `/fuseki/config/jetty.xml` override | [tls-and-proxy.md](operations/tls-and-proxy.md#mode-b-dmz-reverse-proxy-caddy-https--internal-dmz-http-3030) |

## Authentication & Enterprise Identity (Apache Shiro `2.2.1`)

| Feature | Details | Reference |
|---|---|---|
| 4-Role RBAC + fail-closed defaults | `admin`, `write` (`rw_user`), `read` (`ro_user`), `backup` (`backup_user` on `/*/get` only); refuses startup with shipped `change-me` hashes unless `ALLOW_DEFAULT_CREDENTIALS=true` | [operations.md](operations/operations.md#authentication--authorization) |
| Stateless OIDC / Bearer JWT (`AUTH_MODE=jwt`) | Compiled `pgfuseki-shiro-auth.jar` validates `RS256`/`ES256` JWTs against HTTP(S) or `file://` JWKS (`iss`, `aud`, `exp`, `nbf`); maps Azure Entra ID `roles`/`groups` or AWS Cognito `cognito:groups` dynamically (zero static users) | [ADR-002](architecture/002-tls-and-identity.md), [enterprise-identity.md](operations/enterprise-identity.md) |
| Proxy-header & Azure EasyAuth (`AUTH_MODE=proxy-header`) | Parses `X-MS-CLIENT-PRINCIPAL` and `X-Forwarded-User`/`X-Forwarded-Groups`; fails closed without mTLS, shared secret, or explicit `ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true` | [enterprise-identity.md](operations/enterprise-identity.md) |
| Hybrid multi-realm modes | `jwt+basic` and `proxy-header+basic` combine IdP SSO with local `backup_user` or break-glass `admin` | [enterprise-identity.md](operations/enterprise-identity.md) |

## Backup, Restore & Disaster Recovery

| Feature | Details | Reference |
|---|---|---|
| Streaming MVCC engine | `pgfuseki data backup\|list\|verify\|restore\|prune\|lifecycle-policy` (standalone `python -m perfectly_good_fuseki.backup`); `http-stream` (`backup_user`, zero write freeze), `admin-api`, `offline-tdb2`; Python 3.14 `compression.zstd`; dual SHA-256 JSON manifests (`schema_version: 1`); `source_host` provenance & 1m-backdated per-dataset RPO timestamps | [ADR-001](architecture/001-backup-and-dr.md), [operations.md](operations/operations.md#backup--restore) |
| Atomic cold & opt-in live restore | `--mode cold` (default: verify -> `tdb2.tdbloader` -> `jena.textindexer` -> atomic swap + rollback); `--mode live` gated behind `--allow-stale-lucene` | [operations.md](operations/operations.md#atomic-cold-restore-default--recommended) |
| Storage targets | Atomic `filesystem`, write-only AWS S3 (`[s3]`: multipart streaming, GFS tags, SSE/KMS, Object Lock WORM), write-only Azure Blob / ADLS Gen2 (`[azure]`: append-only Block Blob streaming, Blob Index Tags, access tiers, CMK scope, WORM immutability) | [operations.md](operations/operations.md#backup--restore) |
| Client-side AEAD encryption | Optional `[crypto]` chunked AES-256-GCM: `--encryption x25519` (public-key hybrid) and `--encryption aws-kms` (`kms:GenerateDataKey` encrypt-only) | [operations.md](operations/operations.md#client-side-streaming-aead-encryption) |
| Retention & cloud lifecycle | Unified `retention.tiers` drives local non-WORM `data prune` (`min_keep_per_dataset >= 1`) and `data lifecycle-policy --provider aws\|azure` JSON | [operations.md](operations/operations.md#retention-pruning--cloud-lifecycle-policies) |

## Developer Tooling & Verification

| Feature | Details | Reference |
|---|---|---|
| Repo-local CLI (`pgfuseki` / `pgf`) | `version`, `ping`, `auth`, `jena`, `image`, `dev`, `data`, `help` via `uv sync --group dev` | [guide.md](development/guide.md) |
| Automated test suites | 92 offline unit/smoke tests + 25 container integration capabilities (`tests/capabilities.yaml`) against pinned `moto`, `azurite`, and `caddy` with local-first dependency & image preflight checks | [guide.md](development/guide.md#testing) |
