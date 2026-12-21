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

This repository follows standard [Semantic Versioning](https://semver.org/) with Commitizen:

- **Regular PRs do not bump the version.** Merge `feat/`, `fix/`, `chore/`, `refactor/`, and `docs/` PRs into `main`
  without editing `.cz.toml` or `pyproject.toml`. CI verifies `.cz.toml == pyproject.toml` parity on every PR.
- **Versions are bumped only when cutting an explicit release** via a release branch (`release/vX.Y.Z`):
  ```bash
  uv run cz bump --changelog --files-only
  uv lock
  ```
  Merge the release PR into `main`, then create and push the `vX.Y.Z` tag (or trigger `.github/workflows/release.yml`
  via `workflow_dispatch`) to publish the GitHub Release. Git tags and releases are **never** created automatically on
  regular merges.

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

1. Python lint, typecheck, and offline smoke/unit tests:
   ```bash
   uv run ruff check src tests
   uv run ty check src
   uv run pytest -v
   ```
2. Container image build:
   ```bash
   uv run pgfuseki image build
   ```
3. Integration tests (requires Podman or Docker):
   ```bash
   uv run pytest -m integration -v
   ```

Pull requests into `main` enforce **Secret Scan (gitleaks)** and **Static Checks** (including version metadata parity).
After merging into `main`, CI runs **Build Image**, **Vulnerability Scan**, and **Integration Tests** (also available
on demand via `workflow_dispatch`). Always verify image builds and integration tests locally before merging.
