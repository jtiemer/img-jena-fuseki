# Development Guide

Guidelines for developing and contributing to this repository.

## Principles

- **Simplicity**: Follow UNIX and container conventions. Keep scripts minimal and composable.
- **Immutability**: Static software in the image. Customization at runtime via env vars or config mounts.
- **Pinning**: Explicitly pin base image tags, software versions, and tool revisions—nothing left unfastened.
- **Security**: Never commit credentials or secrets.
- **Style**: Concise, evidence-based, emoji-free technical writing, delivered with a straight face.

## Project Structure

| Directory | Contents |
|---|---|
| `config/` | Default Fuseki config (`config.ttl`), authentication (`shiro.ini`), logging (`log4j2.xml`) |
| `src/` | Repo-local Python dev CLI (`uv run pgfuseki`) and operational helpers (`perfectly_good_fuseki`) |
| `tests/` | Offline unit/smoke `pytest` suite (`test_smoke.py`, `test_cli_core.py`, `test_backup_core.py`, `test_backup_s3.py`, `test_backup_azure.py`, `test_backup_crypto.py`, `test_backup_retention.py`, `test_dep_check.py`, `test_tls_config.py`, `test_enterprise_identity.py`, `test_image.py`, `test_dev_cli.py`, `test_jena.py`, `test_ephemeral.py`), container integration suite (`test_integration.py`), and capability registry (`capabilities.yaml`) |
| `docs/` | Architecture overview, development guide, operations guide, runbook, roadmap |
| `certs/` | Corporate CA certificates for TLS interception proxies |

## Python Dev CLI (`pgfuseki` / `pgf`)

Development commands are consolidated in a repo-local Python CLI installed into `.venv/bin/` via `uv sync --group dev`
(not intended for production installation). Activate `.venv` once per shell (`source .venv/bin/activate`) to invoke
`pgfuseki` or its short alias `pgf` directly, or prefix commands with `uv run`. `pgf help` checks `$PATH` for external
`pgf` collisions and warns if another binary is present.

```bash
source .venv/bin/activate
pgf help
pgf version                # exact image tag, commit timestamp, and commits ahead of last release
pgf version --json
pgf ping --port 3030 --wait 30
pgf auth hash-password --user admin --roles admin
pgf jena check
pgf jena bump latest
pgf image build
pgf dev create
pgf dev status --json
pgf data compact
pgf data backup --target-dir ./backups --dev
pgf data verify --target-dir ./backups --dataset default
pgf data restore --mode cold --target-dir ./backups --dev
```

## Build & Prune Image

`uv run pgfuseki image build` uses the pinned `FUSEKI_VERSION` and SHA-512 checksums from `fuseki-versions.env`
(mirrored as `Dockerfile` `ARG` defaults; Apache Jena CLI tools are released in lockstep with Fuseki and
automatically fall back to `archive.apache.org` if rotated off `downloads.apache.org`), detects the container engine
(`podman` preferred, `docker` fallback, overridable via `--runtime`, `PGFUSEKI_RUNTIME`, or `ENGINE`), and tags the
image automatically from git state:

| Build Mode / Git State | Tag Format | Moves `:latest`? | Example |
|---|---|---|---|
| Clean worktree on exact `v<version>` release tag | `<version>` | Yes | `pgfuseki:0.1.17` |
| Untagged commit (`main` or feature branch), clean | `<version>-<commit-sha>` | No | `pgfuseki:0.1.17-c43f276` |
| Uncommitted tracked edits or untracked build inputs | `<version>-<commit-sha>-dirty` | No | `pgfuseki:0.1.17-c43f276-dirty` |
| `--release` / `-r` flag | `<version>` (forced) | Yes | `pgfuseki:0.1.17` |
| `--tag dev` | `<version>-<commit-sha>[-dirty]` (forced) | No | `pgfuseki:0.1.17-c43f276` |
| `--for-tests` / `FOR_TESTS=true` | `<version>-test` | No | `pgfuseki:0.1.17-test` |

`uv run pgfuseki image prune` removes dangling (untagged) local images. Both subcommands support `--dry-run`.

Configuration: `.env.build` sets optional one-off `FUSEKI_VERSION` and `IMAGE_NAME` overrides.

## Pinned Jena / Fuseki Updates & Advisories

- `fuseki-versions.env` pins `FUSEKI_VERSION`, `FUSEKI_SHA512`, and `JENA_CLI_SHA512` (mirrored in `Dockerfile` and
  verified by `tests/test_smoke.py`).
- `uv run pgfuseki jena check [--json]` compares the pinned release against Maven Central / Apache and queries
  [OSV.dev](https://osv.dev) (`org.apache.jena:jena-fuseki-server`, `jena-core`, `jena-arq`) for security advisories;
  fails gracefully when offline or slow.
- `uv run pgfuseki jena bump [latest|<x.y.z>] [--dry-run]` verifies official tarballs and SHA-512 digests on
  `downloads.apache.org` (falling back to `archive.apache.org`) and updates `fuseki-versions.env` and `Dockerfile`
  atomically.
- Interactive CLI runs read a 24h local cache (`~/.cache/pgfuseki/jena-status.json`) and print a concise `stderr`
  notice if an update or advisory is known, refreshing stale caches asynchronously without blocking (opt out with
  `PGFUSEKI_NO_UPDATE_CHECK=1`; automatically disabled in CI and non-TTY/`--json` output).
- `.github/workflows/jena-update-check.yml` runs weekly (and on `workflow_dispatch`) to open or update an
  `upstream-jena` tracking issue whenever a newer Jena/Fuseki release or OSV advisory is detected.

## Run Dev Container

`uv run pgfuseki dev <create|start|stop|restart|upgrade|delete|status|logs>`:

- Persistent, deterministically-named container (`${CONTAINER_NAME}-dev`) and data volume (`${CONTAINER_NAME}-dev-data`).
- Read-only root filesystem with `/fuseki/run` and `/tmp` on `tmpfs`, mounting `FUSEKI_CONFIG_VOLUME` (or repo
  `config/` by default) read-only.
- `create` and `upgrade` accept an optional `[tag]`; without one, they resolve the newest local non-test build tag
  (`<version>-<commit-sha>`) and build locally if absent.
- `upgrade` recreates the container while preserving running/stopped state and data volume.
- `TIME_WAIT`-aware port resolution and `/$/ping` health-gate polling; supports `--dry-run` and `status --json`.
- Offline TDB2 wrappers (`uv run pgfuseki data query|load|compact`) automatically stop a running dev container before
  invoking `--entrypoint tdb2.*` and restart it afterward so TDB2's exclusive JVM lock is respected.
- Streaming backup & restore commands (`uv run pgfuseki data backup|list|verify|restore`, or standalone
  `python -m perfectly_good_fuseki.backup`) stream MVCC N-Quads via `GET /{dataset}/get` (plus `admin-api` and
  `offline-tdb2`), compress in-flight with Python 3.14 `compression.zstd`, write dual SHA-256 JSON manifests to local
  `filesystem` or AWS S3 (`--target-type s3` with Object Lock WORM & GFS tier tags), and perform atomic `--mode cold`
  (`tdb2.tdbloader` + `jena.textindexer`) or opt-in `--mode live` restores.

Configuration: `.env.run` sets `CONTAINER_NAME`, `FUSEKI_PORT`, `FUSEKI_CONFIG_VOLUME`, `REQUIRE_LUCENE`,
`ALLOW_DEFAULT_CREDENTIALS`, and `FUSEKI_ENDPOINT_HEALTH`.

## Testing

- **Offline unit & smoke tests** (`uv run pytest -v`): validates required files, config XML/TTL/INI/YAML/TOML
  well-formedness, `entrypoint.sh` POSIX syntax (the sole remaining shell script in the repo), version parity, and
  all `pgfuseki` CLI modules. Runs in <1 second with zero network calls.
- **Container integration tests** (`uv run pytest -m integration -v`): verifies the OCI image contract (UID/GID
  `10001:10001`, custom JRE, Jena CLI, no `.bat`/`.cmd` files), runtime/security guards (`--read-only`,
  `REQUIRE_LUCENE`, fail-closed default credentials, salted `shiro.ini` override, 3-role Shiro RBAC), structured
  `ConsoleJson` exception encoding, SPARQL `SELECT`/`ASK`/`CONSTRUCT`/`DESCRIBE` + content negotiation, SPARQL Update,
  graph isolation, Lucene fulltext across all 5 configured predicates (`text` & `text_long`), GSP, SHACL, restart
  persistence, offline `tdb2.tdbquery`/`tdb2.tdbloader`/`jena.textindexer`/`tdb2.tdbcompact`, online `/$/compact/default`,
  streaming backup + atomic cold restore DR drills, and S3 Object Lock WORM DR drills against `motoserver/moto`,
  printing a capability coverage summary (`tests/capabilities.yaml`).

## Pre-Commit Hooks

Configured in `.pre-commit-config.yaml`. Install:

```bash
uv run pre-commit install
uv run pre-commit install --hook-type commit-msg
```

### Hooks

| Hook | Stage | Scope |
|---|---|---|
| `trailing-whitespace`, `end-of-file-fixer`, `check-merge-conflict`, `check-xml`, `check-yaml`, `check-toml`, `check-json`, `check-added-large-files`, `detect-private-key`, `check-executables-have-shebangs`, `no-commit-to-branch` | `commit` | General formatting, syntax, secret/size hygiene, main-branch guard |
| `gitleaks` | `commit` | Secret detection |
| `uv-lock` | `commit` | `uv.lock` freshness check |
| `ruff`, `ruff-format` | `commit` | Python linting (including Bandit `S` rules) and formatting |
| `ty-check` | `commit` | Python type checking (`uv run ty check src`) |
| `no-local-home-paths` | `commit` | Blocks hardcoded `/home/<user>/` paths |
| `shellcheck` (`shellcheck-py`) | `commit` | Shell script linting |
| `shfmt` | `commit` | Shell script formatting (`-i 2 -ci`) |
| `hadolint` | `commit` | Dockerfile linting |
| `commitizen` | `commit-msg` | Conventional Commits validation |
| `local-trivy-config` | `manual` | Opt-in Trivy config scan (`CRITICAL`/`HIGH`) |

## CI/CD Pipeline

GitHub Actions workflow (`.github/workflows/ci.yml`) runs on pull requests into `main`, pushes to `main`, and manual
`workflow_dispatch` triggers with least-privilege permissions (`contents: read` by default):

1. **Secret Scan** (all triggers) — checks out full git history (`fetch-depth: 0`) and runs Gitleaks across commit
   history.
2. **Static Checks** (all triggers) — verifies `.cz.toml == pyproject.toml` version parity, syncs the locked `uv` dev
   environment (`pyproject.toml`/`uv.lock`, Python `>=3.14`), installs checksum-verified Hadolint/Trivy (`ci-tools.env`),
   and runs `pre-commit run --all-files`, `ruff`, `ty`, offline `pytest`, and `trivy config` (`CRITICAL`/`HIGH`). On
   manual `workflow_dispatch` and pre-release (`release.yml`), offline unit/smoke checks also run across the supported
   Python compatibility matrix (`3.14`, `3.15`).
3. **Build Image** (`push` to `main` on `linux/amd64`; `workflow_dispatch` on native `linux/amd64` + `linux/arm64` via
   `ubuntu-latest` and `ubuntu-24.04-arm`) — builds `pgfuseki:${GITHUB_SHA}-<arch>` once via
   `uv run pgfuseki image build` and exports it as a short-lived workflow artifact.
4. **Vulnerability Scan** (`push` to `main` and `workflow_dispatch`) — scans each exported image artifact with
   checksummed Trivy (`TRIVY_LINUX_64BIT_SHA256` / `TRIVY_LINUX_ARM64_SHA256` in `ci-tools.env`, `CRITICAL`/`HIGH`,
   ignoring unfixed).
5. **Integration Tests** (`push` to `main` and `workflow_dispatch`) — loads each exact exported image artifact and runs
   `uv run pytest -m integration -v` with capability coverage reported to `$GITHUB_STEP_SUMMARY`.

GitHub Release and GHCR container publishing are handled via `.github/workflows/release.yml` on `v*` tag pushes or
`workflow_dispatch`:
1. Runs the Python compatibility matrix (`3.14`, `3.15`) and verifies the release tag matches `.cz.toml` and
   `pyproject.toml`.
2. Builds, Trivy-scans, generates validated CycloneDX JSON SBOMs (`trivy image --format cyclonedx`), and runs all 15
   integration tests natively on both `linux/amd64` (`ubuntu-latest`) and `linux/arm64` (`ubuntu-24.04-arm`), uploading
   the exact verified image tarballs and SBOMs only after all checks pass.
3. In `publish-release` (the sole job granted write permissions), loads and pushes those exact verified artifacts with
   zero rebuilds to `ghcr.io/<owner>/pgfuseki` (overridable via `vars.IMAGE_REGISTRY` / `vars.IMAGE_NAME` for forks),
   assembles a single multi-arch OCI manifest list tagged `:X.Y.Z`, `:X.Y` (plus `:X` for `>=1.0`), and `:latest`
   (skipped for pre-releases), attaches GitHub SLSA build provenance (`actions/attest-build-provenance`) and per-arch
   CycloneDX SBOM attestations (`actions/attest-sbom`), and creates the GitHub Release with source archive, CycloneDX
   SBOMs, `SHA256SUMS.txt`, immutable digests, and bundled dependency versions.

### Dependency management

Dependabot (`.github/dependabot.yml`) monitors GitHub Actions (SHA-pinned), Dockerfile base images, and `uv`
dependencies weekly targeting `main`, with grouped PRs per ecosystem. Hadolint and Trivy versions/checksums are pinned
in `ci-tools.env`.

## Version Management

- Version is tracked in `.cz.toml` (`[tool.commitizen] version`) and mirrored in `pyproject.toml` (`[project] version`).
- Regular PRs into `main` do **not** bump the version; CI enforces `.cz.toml == pyproject.toml` parity.
- Releases are cut explicitly via `uv run cz bump --changelog --files-only` on a `release/vX.Y.Z` PR, followed by
  tagging `vX.Y.Z` on `main` and publishing via `.github/workflows/release.yml`.
