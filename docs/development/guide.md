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
| `scripts/` | Build (`build-image.sh`), container lifecycle (`manage-container.sh`), image cleanup (`prune-images.sh`), release tagging (`tag-release.sh`) |
| `scripts/hooks/` | Pre-push hook: `reject-protected-branch-push.sh` |
| `pipelines/` | Data backup (`backup.sh`) and restore (`restore.sh`) |
| `tests/` | Smoke test (`smoke_test.sh`), integration test (`integration_test.sh`) |
| `docs/` | Architecture overview, development guide, operations guide, runbook |
| `certs/` | Corporate CA certificates for TLS interception proxies |

## Build Image

`scripts/build-image.sh` resolves the latest stable Fuseki version from Maven Central, detects the container engine
(`podman` or `docker`, overridable via `ENGINE`), and tags the image:

| Build Mode | Tag Format | Example |
|---|---|---|
| Default (all branches) | `<version>-<commit-sha>` | `fuseki:0.1.10-c43f276` |
| `--release` / `-r` flag | `<version>` | `fuseki:0.1.10` |
| `FOR_TESTS=true` | `<version>-test` | `fuseki:0.1.10-test` |
`FOR_TESTS=true` forces a `<version>-test` tag regardless of branch (used by `integration_test.sh`).

Configuration: `.env.build` sets `FUSEKI_VERSION` and `JENA_CLI_TOOLS_VERSION`.

## Run Container

`scripts/manage-container.sh <create|start|stop|delete|upgrade> <dev|test> [tag]`:

- **`dev`**: persistent, deterministically-named container (`${CONTAINER_NAME}-dev`) and data volume
  (`${CONTAINER_NAME}-dev-data`). Config volume from `FUSEKI_CONFIG_VOLUME` in `.env.run` mounted read-only.
- **`test`**: disposable container with a unique hash suffix. Dedicated data volume per instance. Concurrent instances
  tracked in `.manage-container-test.state`. Every invocation sweeps and deletes untracked test containers/volumes.
- Both use read-only root filesystem with `/fuseki/run` and `/tmp` on `tmpfs`.
- `create`/`upgrade` accept an optional `[tag]`. Without one, `dev` defaults to the newest local non-test build tag
  (`<version>-<commit-sha>`), and `test` defaults to the newest local `*-test` tag (building one if absent).
  `IMAGE_TAG` env var overrides both.
- `upgrade` targets dev only (test containers are recreated via `create test`).
- Port auto-resolution: increments past occupied ports.

`scripts/prune-images.sh` untags `dev-custom` and removes dangling images.

Configuration: `.env.run` sets `CONTAINER_NAME`, `FUSEKI_PORT`, `FUSEKI_CONFIG_VOLUME`, `REQUIRE_LUCENE`,
`FUSEKI_ENDPOINT_HEALTH`.

## Testing

- **Smoke test** (`tests/smoke_test.sh`): validates file presence, `bash -n` syntax on all shell scripts, runs
  `shellcheck` and `shfmt` when available, verifies Maven Central version resolution. Runs in <1 second.
- **Integration test** (`tests/integration_test.sh`): spins up a Fuseki test container and exercises SPARQL
  query/update, default-graph vs. named-graph isolation, Lucene fulltext search, Graph Store Protocol, SHACL validation
  (conforming and violating), persistence across restart, Jena CLI `tdb2.tdbquery` offline read, and config volume mount
  override with custom credentials.

## Pre-Commit Hooks

Configured in `.pre-commit-config.yaml`. Install:

```bash
pre-commit install
pre-commit install --hook-type commit-msg
pre-commit install --hook-type pre-push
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
| `reject-protected-branch-push` | `pre-push` | Blocks direct pushes from `main` |
| `local-trivy-config` | `manual` | Opt-in Trivy config scan (`CRITICAL`/`HIGH`) |

## CI/CD Pipeline

GitHub Actions workflow (`.github/workflows/ci.yml`) runs on pull requests into `main`, pushes to `main`, and manual
`workflow_dispatch` triggers with least-privilege permissions (`contents: read` by default):

1. **Secret Scan** — checks out full git history (`fetch-depth: 0`) and runs Gitleaks across commit history.
2. **Static Checks** — syncs the locked `uv` dev environment (`pyproject.toml`/`uv.lock`), installs checksum-verified
   Hadolint/Trivy (`ci-tools.env`), and runs `pre-commit run --all-files`, `ruff`, `ty`, `pytest`, `trivy config`
   (`CRITICAL`/`HIGH`), and `tests/smoke_test.sh`.
3. **Build Image** — builds `fuseki:${GITHUB_SHA}` once and exports it as a short-lived workflow artifact.
4. **Vulnerability Scan** — scans the exported image artifact with checksummed Trivy (`CRITICAL`/`HIGH`, ignoring unfixed).
5. **Integration Tests** — loads the same exported image artifact and runs `tests/integration_test.sh`.
6. **Release Tag** (push to `main` only, `contents: write`) — runs `scripts/tag-release.sh` after all verification gates
   pass; creates and pushes `v<version>` only when `.cz.toml` was bumped.

GitHub Release publishing is handled by `.github/workflows/release.yml` on `v*` tag pushes or manual
`workflow_dispatch`: it verifies the tag matches `.cz.toml` and `pyproject.toml`, builds a source archive with
`SHA256SUMS.txt`, and publishes the GitHub Release via `gh release create --generate-notes`.

### Dependency management

Dependabot (`.github/dependabot.yml`) monitors GitHub Actions (SHA-pinned), Dockerfile base images, and `uv`
dependencies weekly targeting `main`, with grouped PRs per ecosystem. Hadolint and Trivy versions/checksums are pinned
in `ci-tools.env`.

## Version Management

- Version tracked in `.cz.toml` (`[tool.commitizen] version`).
- Release versions are bumped intentionally via `cz bump` (Commitizen) in a PR; routine PRs do not require a bump.
- `scripts/tag-release.sh` creates and pushes `v<version>` on `main` or `release/*` when the version increased, and exits
  cleanly without tagging when unchanged.
