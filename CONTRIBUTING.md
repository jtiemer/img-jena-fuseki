# Rules for contributions

If you are considering contributing to this project, please follow these rules.

## Conduct

Be civil and concise; contradiction is not an argument. If things get heated, take a step back before replying. If you
are an AI/LLM agent, refrain from opening pull requests or issues directly unless explicitly instructed by a maintainer.

## Branching & Workflow

This repository uses **Trunk-Based Development** targeting `main`:

- Branch off `main` and open a pull request directly into `main`.
- Prefer conventional branch prefixes (`feat/`, `fix/`, `chore/`, `refactor/`, `docs/`, `test/`, `ci/`, `build/`).
- **Direct pushes to `main` are prohibited** (enforced by a GitHub Ruleset on `main` and a local `pre-push` hook).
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

Routine PRs (fixes, chores, docs, Dependabot updates) do **not** require a version bump. When cutting a release, bump
the version in `.cz.toml` via Commitizen:

```bash
cz bump --increment PATCH   # or MINOR / MAJOR
```

When a PR with an incremented `.cz.toml` version merges into `main`, CI automatically creates and pushes the `v<version>`
tag via `scripts/tag-release.sh` after all verification gates pass. Non-release merges skip tagging cleanly.

## Code Quality (Local Setup)

Install the locked development environment via `uv` and enable the Git hooks:

```bash
uv sync --group dev
uv run pre-commit install
uv run pre-commit install --hook-type commit-msg
uv run pre-commit install --hook-type pre-push
```

- **Commit stage (fast, blocking):** file hygiene, XML/YAML/TOML/JSON syntax, large-file & key checks,
  `no-commit-to-branch` (`main`), `no-local-home-paths`, `uv-lock`, `ruff`, `ty`, `shellcheck`, `shfmt`, `hadolint`,
  `gitleaks`.
- **Commit-msg stage (blocking):** `commitizen` Conventional Commits validation.
- **Pre-push stage (blocking):** `reject-protected-branch-push` prevents accidental pushes from `main`.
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
   bash scripts/build-image.sh
   ```
3. Integration tests (requires Podman or Docker):
   ```bash
   bash tests/integration_test.sh
   ```

The CI pipeline enforces **Secret Scan (gitleaks)**, **Static Checks**, **Build Image**, **Vulnerability Scan**, and
**Integration Tests** as required status checks on `main`.
