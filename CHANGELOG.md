# Changelog

All notable changes to `perfectly-good-fuseki` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Commitizen (`cz ch`) is configured with
`changelog_incremental = true` and `change_type_map` aligned with these categories.

## [Unreleased]

### Added

- Backup, restore, and disaster recovery architecture ADR (`docs/architecture/backup-and-dr.md`) (#139).
- Persistent `FUSEKI_BACKUPS` symlink (`$FUSEKI_BASE/backups -> /fuseki/data/backups`) in `entrypoint.sh` for
  `--read-only` rootfs compatibility and dedicated least-privilege `backup_user` role (`backup = gsp:read` on `/*/get`
  only) with fail-closed startup guard (#140).
- Core Python streaming backup & atomic cold/live restore engine (`src/perfectly_good_fuseki/backup/`, CLI
  `pgfuseki data backup|list|verify|restore`, standalone `python -m perfectly_good_fuseki.backup`) with strict
  fail-closed YAML/TOML/env/CLI config, secret references (`env://`, `file://`), unified GFS `retention.tiers`,
  Python 3.14 stdlib `compression.zstd`, dual SHA-256 JSON manifests (`schema_version: 1`), atomic `filesystem` target,
  atomic `--mode cold` restore (`tdb2.tdbloader` + `jena.textindexer`), and opt-in `--mode live` restore (#141).
- AWS S3 (and S3-compatible) `S3BackupTarget` adapter (`pip install 'perfectly-good-fuseki[s3]'`, optional `boto3>=1.35`)
  with strictly write-only backup posture, bounded-memory streaming multipart uploads, GFS tier tagging, SSE
  (`AES256` / `aws:kms`), S3 Object Lock WORM (`COMPLIANCE` / `GOVERNANCE` + `RetainUntilDate`), and automated
  end-to-end DR drills against `motoserver/moto` (#142).
- Local-first Python dev/test dependency version & `uv.lock` drift preflight warnings (`tests/dep_check.py`),
  pinned multi-arch `MOTO_VERSION=5.2.7` in `ci-tools.env` with local-first `moto_image` fixture, and local-first
  `hadolint`/`trivy` checks in `.github/workflows/ci.yml` (#148).
- Opt-in non-WORM GFS retention pruning (`pgfuseki data prune`, enforcing `min_keep_per_dataset >= 1` safety floor and
  `--dry-run`) and generated AWS S3 `PutBucketLifecycleConfiguration` JSON (`pgfuseki data lifecycle-policy`) driven
  from the unified `retention.tiers` schema (#33).
- Pluggable in-flight client-side streaming AEAD encryption (`--encryption x25519` hybrid public-key and
  `--encryption aws-kms` encrypt-only envelope encryption, optional `cryptography>=44.0` extra `[crypto]`), manifest
  `encryption_metadata` backward-compatible with `schema_version: 1`, and Moto S3+KMS zero-plaintext DR drill (#143).
- Backup filename & manifest provenance (`source_host`, overridable via `source.host` / `PGFUSEKI_BACKUP_SOURCE_HOST` /
  `--source-host`) and per-dataset conservative RPO timestamps (`created_at` backdated by 1 minute from `started_at`,
  with exact `started_at`/`completed_at` recorded in the manifest).
- Azure Blob Storage / ADLS Gen2 `AzureBlobBackupTarget` adapter (`--target-type azure-blob`, optional
  `azure-storage-blob>=12.24` extra `[azure]`) with strictly append-only Block Blob streaming (`overwrite=False` /
  `If-None-Match: *`), Blob Index Tags & metadata, access-tier mapping, CMK `encryption_scope`, version-level WORM
  immutability (`Locked`/`Unlocked`), `pgfuseki data lifecycle-policy --provider azure`, pinned local-first
  `AZURITE_VERSION=3.38.0`, and end-to-end Azurite DR drill (#34).
- Architecture Decision Record for TLS/mTLS, DMZ reverse proxies, and enterprise Shiro identity
  (`docs/architecture/tls-and-identity.md`).
- Native Jetty 12 TLS/HTTPS listener (`ENABLE_TLS=true`, `TLS_PORT=8443`, TLS 1.2/1.3 only, plaintext `:3030` closed by
  default) supporting both PKCS12/JKS (`TLS_KEYSTORE_PATH` + `TLS_KEYSTORE_PASSWORD_FILE`/`TLS_KEYSTORE_PASSWORD`) and
  PEM (`TLS_CERT_PATH` + `TLS_KEY_PATH` converted via bundled `openssl` into ephemeral `0600` PKCS12 on `/fuseki/run`
  `tmpfs`), optional mTLS (`TLS_CLIENT_AUTH=want|need`), opt-in `TRUST_PROXY_HEADERS=true`
  (`ForwardedRequestCustomizer`), TLS/mTLS-aware `HEALTHCHECK`, pinned `CADDY_VERSION=2.11.9-alpine` 3-topology DMZ
  integration tests, and step-by-step operator guide (`docs/operations/tls-and-proxy.md`) (#18).
- Compiled Apache Shiro `2.2.1` enterprise identity plugin (`src/shiro-auth` -> `pgfuseki-shiro-auth.jar`) supporting
  opt-in `AUTH_MODE=basic|jwt|proxy-header|jwt+basic|proxy-header+basic` with stateless RS256/ES256 JWKS validation,
  dynamic group/role-to-Fuseki-role mapping (Azure Entra ID App Roles/Security Groups, AWS Cognito `cognito:groups`),
  Azure EasyAuth `X-MS-CLIENT-PRINCIPAL` and `X-Forwarded-User`/`X-Forwarded-Groups` with fail-closed mTLS / shared
  secret / VLAN opt-in guards, adversarial Caddy DMZ integration tests, and step-by-step operator guide
  (`docs/operations/enterprise-identity.md`) (#29).

## [0.2.0] - 2026-12-21

### Added

- Repo-local Python development CLI (`uv run pgfuseki`) reusing core helpers from `llama-handler`:
  - `pgfuseki image build|prune|resolve-version` with portable semver fallback and `--dry-run` (#88).
  - `pgfuseki dev create|start|stop|restart|upgrade|delete|status|logs` with `TIME_WAIT`-aware port probing,
    `/$/ping` health gate, state-preserving upgrade, and `--json` output (#89).
  - `pgfuseki data query|load|compact` lock-safe offline TDB2 wrappers (#89).
  - `pgfuseki auth hash-password`, `pgfuseki ping`, and `pgfuseki version [--json]` (#87).
  - Short `.venv` CLI alias `pgf` with `$PATH` collision detection, structured `help [command]` and per-group help,
    and Variant A `pgf version` output reporting exact image-tag parity, ISO commit timestamp, and explicit
    `N commit(s) ahead of <release-tag>` distance (#109).
  - `pgfuseki jena check [--json]` and `pgfuseki jena bump [latest|<x.y.z>]` for pinned Apache Jena/Fuseki
    version management, OSV.dev security advisory checks, and non-blocking 24h cached TTY update notices (#103).
- Pinned `FUSEKI_VERSION` and official Apache SHA-512 checksums in `fuseki-versions.env` (mirrored as `Dockerfile`
  `ARG` defaults with automatic `archive.apache.org` fallback) and weekly `.github/workflows/jena-update-check.yml`
  monitoring (#103).
- Pure `pytest` offline smoke suite (`tests/test_smoke.py`) and ephemeral container integration suite
  (`tests/test_integration.py`) covering OCI contract, RBAC, fail-closed auth, RDF/Lucene/GSP/SHACL,
  persistence, offline Jena CLI, and `ConsoleJson` exceptions with capability coverage reporting
  (`tests/capabilities.yaml` -> `$GITHUB_STEP_SUMMARY`) (#90, #99).
- Full-history Gitleaks CI job, SHA-pinned GitHub Actions, manual `.github/workflows/release.yml`,
  Dependabot grouped PRs, `uv`/`ruff`/`ty` tooling, and `.cz.toml == pyproject.toml` version parity checks (#77, #86, #101).
- Multi-arch OCI index digest pinning (`@sha256:...`) for `eclipse-temurin:25-jdk-alpine` and `alpine:3.25`,
  standard `org.opencontainers.image.*` labels + `io.github.jtiemer.fuseki.version`, and `/$/ping` `HEALTHCHECK` (#71).
- Immutable multi-arch (`linux/amd64` + `linux/arm64`) GHCR release publishing (`ghcr.io/jtiemer/pgfuseki`), GitHub
  SLSA build provenance (`actions/attest-build-provenance`), 3-tier tagging contract, and `SECURITY.md` (#126).

### Changed

- Renamed default container image from `fuseki` to `pgfuseki` (#80).
- Upgraded runtime base image to `alpine:3.25` (#63) and switched unprivileged runtime user `fuseki` to
  high non-root UID/GID `10001:10001` (#77).
- Exposed read-only Graph Store Protocol (`fuseki:gsp-r`) on `/default/get` separately from read/write
  `/default/data` (#64).
- Gated heavy CI image build, Trivy image scan, and integration tests to post-merge `push` on `main`
  and manual `workflow_dispatch` to avoid redundant PR builds and preserve build-once artifacts (#86).
- Moved `ROADMAP.md` to `docs/ROADMAP.md` and standardized `CHANGELOG.md` (#94).
- Aligned versioning and image tagging with standard SemVer + git-tag provenance: versions bump only on explicit
  releases (`cz bump --changelog`), `pgfuseki image build` tags clean `v<version>` checkouts as `<version>` (+ `:latest`),
  and untagged or dirty builds receive `<version>-<sha>[-dirty]` without overwriting `:latest` (#101).
- Hardened unit and integration test suites (fixture-isolated seeding, `--read-only` write-denial verification,
  SKOS/negative Lucene checks, GSP `DELETE`, expanded Shiro RBAC and partial default-credential override tests, and
  constant-time `hmac.compare_digest` in Shiro hash verification) (#99).
- Added native `linux/amd64` (`ubuntu-latest`) and `linux/arm64` (`ubuntu-24.04-arm`) multi-architecture container
  build, checksum-verified Trivy CVE scan (`TRIVY_LINUX_ARM64_SHA256`), and integration test matrices on
  `workflow_dispatch` (`ci.yml`) and pre-release (`release.yml`) (#121).
- Raised minimum Python requirement for the repo-local dev CLI to `>=3.14` (modernized for PEP 649 deferred
  annotations and PEP 758 exception syntax), added a `["3.14", "3.15"]` Python compatibility matrix in
  `release.yml` and `ci.yml` (`workflow_dispatch`), and added live/dynamic status badges to `README.md` (#119).
- Expanded container integration coverage to all 5 configured Lucene predicates (`rdfs:label`, `skos:prefLabel`,
  `skos:altLabel`, `rdfs:comment`, `skos:definition`), SPARQL `ASK`/`CONSTRUCT`/`DESCRIBE` + content negotiation
  (Turtle, JSON-LD, RDF/XML, CSV), offline `tdb2.tdbloader` + `jena.textindexer` + `tdb2.tdbcompact`, online
  `/$/compact/default`, and a complete `(principal, endpoint, HTTP verb)` RBAC & partial-override truth table (#115,
  #117).
- Expanded Apache Shiro RBAC to three default roles/users (`admin`, `rw_user`, `ro_user`), separating dataset
  read/write (`rw_user`) from control-plane `/$/**` administration (`admin`), renaming `reader` -> `ro_user`, and
  extending the `entrypoint.sh` fail-closed startup guard to all three shipped hashes (#113).
- Replaced hardcoded `-Xms512m -Xmx1g` `JVM_ARGS` defaults with container-aware
  `-XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0` and configured Conventional Commit prefixes
  (`fix(deps)` / `chore(deps)`) in `.github/dependabot.yml` (#71).

### Fixed

- Enforced Apache Shiro RBAC rules in `config/shiro.ini` so `reader` is strictly read-only (`403` on
  SPARQL Update, GSP writes/deletes, and `/$/**` admin endpoints; `200` on query, `/get`, and SHACL) (#64).
- Removed plaintext HTTP downgrade (`sed s/https/http`) for Alpine `apk` repositories in both `Dockerfile`
  stages (#65).
- Verified SHA-512 checksums (`sha512sum -c`) on Apache Jena Fuseki and Jena CLI tarball downloads before
  extraction (#66).
- Made corporate CA certificates optional in `Dockerfile` (replacing placeholder `certs/enterprise-certs.crt`
  with `certs/.gitkeep`) and propagated validated PEM certs into Stage 1 OS, custom JRE `cacerts`, and
  Stage 2 OS trust stores (#67).
- Replaced unsalted `Sha256CredentialsMatcher` with Shiro `PasswordMatcher` + `DefaultPasswordService`
  (salted 500,000-iteration `$shiro1$SHA-256$` dev defaults; `$shiro2$argon2id$` supported) and added a
  fail-closed startup guard requiring explicit `ALLOW_DEFAULT_CREDENTIALS=true` for shipped dev hashes (#68).
- Fixed `ConsoleJson` in `config/log4j2.xml` (`alwaysWriteExceptions="false"` +
  `"exception":"%enc{%throwable}{JSON}"`) so multiline Java stack traces remain valid single-line JSON (#70).
- Fixed `docs/operations/runbook.md` Lucene verification steps to insert and query indexed `rdfs:label` (#75, #99).
- Qualified `Dockerfile` base image references (`docker.io/library/...`) for Podman compatibility without a
  permissive `registries.conf` short-name table (#105).
- Fixed `pgf` alias self-collision false positives on symlinked `.venv` Python executables and applied consistent
  TTY-aware ANSI styling across CLI commands (#111).
- Added strictly fingerprint-scoped `.gitleaksignore` for 6 verified historical dev-placeholder findings surfaced by
  full-history `workflow_dispatch` scans (#123).

### Removed

- Retired all development and test Bash scripts (`scripts/build-image.sh`, `scripts/prune-images.sh`,
  `scripts/manage-container.sh`, `scripts/tag-release.sh`, `scripts/hooks/reject-protected-branch-push.sh`,
  `pipelines/backup.sh`, `pipelines/restore.sh`, `tests/smoke_test.sh`, `tests/integration_test.sh`),
  leaving `entrypoint.sh` as the sole POSIX shell script inside the container image (#86, #88, #90).

## [0.1.10] - 2026-08-12

### Changed

- Switched repository workflow to Trunk-Based Development targeting `main` and refined image tagging (#61).

### Removed

- Removed legacy Terraform scaffolding from the repository (#61).

## [0.1.0] - 2026-08-10

### Added

- Custom minimal JRE built via `jlink`/`jdeps` in a multi-stage build, reducing image size from ~294 MB
  to ~167 MB.
- Pruning of Windows scripts (`*.bat`, `*.cmd`) and unused binaries in Stage 1.
- Dependabot, Trivy container CVE scanning, and GitHub Actions pre-commit caching.

### Changed

- Switched builder stage to `eclipse-temurin:21-jdk-alpine` and runtime stage to `alpine:3.20` with the
  custom JRE.
- Retired `tfsec` in favor of `trivy config`.

### Fixed

- Added `apk upgrade --no-cache` in both `Dockerfile` stages to patch OS CVEs.
- Fixed non-root config directory permissions in integration tests.

## [0.0.7] - 2026-08-10

### Added

- Explicit `ENGINE: docker` in CI and standalone Hadolint/Trivy CI tooling installs.

### Fixed

- Upgraded Alpine base packages in `Dockerfile`.

## [0.0.6] - 2026-08-10

### Added

- Concurrent test container lifecycle, port auto-resolution, and `FOR_TESTS=true` image tagging.

## [0.0.5] - 2026-08-09

### Changed

- Replaced CI auto-bump with manual Commitizen version bumps and pre-push governance hooks.

## [0.0.4] - 2026-08-09

### Added

- Local image pruning and consolidated dev/test container lifecycle scripting.

## [0.0.3] - 2026-08-09

### Added

- Bundled Apache Jena CLI tools (`tdb2.tdbloader`, `tdb2.tdbquery`, `tdb2.tdbcompact`, `tdb2.tdbbackup`,
  `tdb2.tdbdump`, `tdb2.xloader`) at `JENA_HOME=/fuseki/app/jena-cli`.

## [0.0.2] - 2026-08-09

### Added

- Dev container upgrade workflow preserving persistent data volumes and running/stopped state.

## [0.0.1] - 2026-08-08

### Added

- Initial multi-stage Apache Jena/Fuseki container image with TDB2 persistence, embedded Lucene fulltext
  search, read-only root filesystem, Apache Shiro HTTP Basic auth, log4j2 structured logging, CI pipeline,
  and initial documentation.

[Unreleased]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.1.10...v0.2.0
[0.1.10]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.1.0...v0.1.10
[0.1.0]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.7...v0.1.0
[0.0.7]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.6...v0.0.7
[0.0.6]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.5...v0.0.6
[0.0.5]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.4...v0.0.5
[0.0.4]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.3...v0.0.4
[0.0.3]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.2...v0.0.3
[0.0.2]: https://github.com/jtiemer/perfectly-good-fuseki/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/jtiemer/perfectly-good-fuseki/releases/tag/v0.0.1
