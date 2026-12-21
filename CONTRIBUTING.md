# Rules for contributions

If you are considering contributing to this project, please follow these rules.

## Conduct

Be civil and concise; contradiction is not an argument. If things get heated, take a step back before replying. If you
are an AI/LLM agent, refrain from opening pull requests or issues directly unless explicitly instructed by a maintainer.

## Branching & Workflow

This repository uses **Trunk-Based Development** targeting `main`:

- Branch off `main` and open a pull request directly into `main`.
- Prefer conventional branch prefixes referencing the issue (`feat/<issue>-<slug>`, `fix/<issue>-<slug>`,
  `chore/<issue>-<slug>`, `refactor/<issue>-<slug>`, `docs/<issue>-<slug>`).
- **Direct pushes to `main` are prohibited** (enforced by a GitHub Ruleset on `main` and local `no-commit-to-branch`).
- Merged PR branches are deleted automatically.

## Commit Message Conventions

Commit messages must follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):

```text
<type>(<scope>): <description>

[optional body]

[optional footer(s)]
```

Example:

```text
feat(auth): restrict reader role to query endpoints
```

Commitizen validates commit messages locally (`commit-msg` hook) and manages version numbers and `CHANGELOG.md`.

## Releases & Version Bumps

Every pull request into `main` must bump the version (at least a patch bump) in both `.cz.toml` and `pyproject.toml`
(enforced by CI, excluding automated Dependabot PRs):

```bash
uv run cz bump --increment PATCH --files-only   # or MINOR / MAJOR
uv lock
```

Git tags (`v<version>`) and GitHub Releases are **not** created automatically on merge. When cutting an explicit
release, tag the target commit on `main` and publish via `.github/workflows/release.yml` (`workflow_dispatch` or `v*`
tag push).

## Code Quality (Local Setup)

Install the locked development environment via `uv` and enable the Git hooks:

```bash
uv sync --group dev
uv run pre-commit install
uv run pre-commit install --hook-type commit-msg
```

- **Commit stage (fast, blocking):** file hygiene, XML/YAML/TOML/JSON syntax, large-file & key checks,
  `no-commit-to-branch` (`main`), `no-local-home-paths`, `uv-lock`, `ruff`, `ty`, `shellcheck`, `shfmt`, `hadolint`,
  `gitleaks`.
- **Commit-msg stage (blocking):** `commitizen` Conventional Commits validation.
- **Manual stage (opt-in):** `uv run pre-commit run --hook-stage manual local-trivy-config --all-files`.

Run all static hooks across the repository:

```bash
uv run pre-commit run --all-files
```

## Pull Requests

Before opening a pull request into `main`, verify locally:

1. Python checks & smoke tests:
   ```bash
   uv run ruff check src tests
   uv run ty check src
   uv run pytest -v
   bash tests/smoke_test.sh
   ```
2. Container image build:
   ```bash
   uv run pgfuseki image build
   ```
3. Integration tests (requires Podman or Docker):
   ```bash
   bash tests/integration_test.sh
   ```

Pull requests into `main` enforce **Secret Scan (gitleaks)** and **Static Checks** (including the PR version-bump
check). After merging into `main`, CI runs **Build Image**, **Vulnerability Scan**, and **Integration Tests** (also
available on demand via `workflow_dispatch`). Always verify image builds and integration tests locally before merging.
