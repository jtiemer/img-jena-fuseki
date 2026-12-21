# Apache Jena/Fuseki Database Service (container image)

[![CI/CD Pipeline](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/ci.yml)
[![Upstream Jena Check](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/jena-update-check.yml/badge.svg)](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/jena-update-check.yml)
[![Release](https://img.shields.io/github/v/release/jtiemer/perfectly-good-fuseki)](https://github.com/jtiemer/perfectly-good-fuseki/releases)
[![Fuseki](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjtiemer%2Fperfectly-good-fuseki%2Fmain%2Ffuseki-versions.env&search=FUSEKI_VERSION%3D%28%5B0-9.%5D%2B%29&replace=%241&label=Fuseki&color=blue)](fuseki-versions.env)
[![Python](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjtiemer%2Fperfectly-good-fuseki%2Fmain%2Fpyproject.toml&query=%24.project.requires-python&label=Python&color=3776AB)](pyproject.toml)
[![License](https://img.shields.io/github/license/jtiemer/perfectly-good-fuseki)](LICENSE)

> **It wears a shirt and a tie. Clearly, it must be enterprise-grade.**
>
> Is this the best Fuseki image since sliced bread? No. Can it tie its own shoelaces? Also no. Does it look respectable
> with its shirt and tie? Strictly speaking, no, but to the casual observer it will totally pass as a professional,
> enterprise-grade container image.

---

A container image packaging [Apache Jena/Fuseki](https://jena.apache.org/documentation/fuseki2/index.html) with
embedded Lucene fulltext search, Apache Shiro authentication, Apache Jena CLI tools, and persistent TDB2 storage.
Compatible with Docker and Podman. Preconfigured for immediate development use; production deployments override
configuration via volume mounts.

The image uses a custom minimal JRE built with `jlink`/`jdeps` on an `alpine:3.25` base, reducing the total image size
to ~167 MB while retaining full Fuseki, Lucene, and Jena CLI tool functionality. Nothing essential has been removed;
the process is merely quiet between requests.

## Default Configuration

The image ships with:

* A TDB2 dataset named `default`
* Lucene fulltext search on `rdfs:label`, `skos:prefLabel`, `skos:altLabel` (field `text`) and `rdfs:comment`,
  `skos:definition` (field `text_long`)
* HTTP API endpoints (port 3030, Basic Auth required unless noted):
    * SPARQL 1.1 Query: `/default/query` (`admin`, `rw_user`, `ro_user`)
    * SPARQL 1.1 Update: `/default/update` (`admin`, `rw_user`)
    * SHACL Validation: `/default/shacl` (`admin`, `rw_user`, `ro_user`)
    * Graph Store Protocol (read-only): `/default/get` (`admin`, `rw_user`, `ro_user`)
    * Graph Store Protocol (read/write): `/default/data` (`admin`, `rw_user`)
    * Health Check: `/$/ping` (unauthenticated; confirms it has not ceased to be)
    * Server Info & Admin: `/$/server`, `/$/**` (`admin` only)
* Default users (`config/shiro.ini`, salted 500,000-iteration SHA-256 via Shiro `PasswordMatcher`; blocked at startup
  unless `ALLOW_DEFAULT_CREDENTIALS=true` is explicitly set for local development):
    * `admin` / `change-me` (unrestricted: server admin + dataset read/write)
    * `rw_user` / `change-me` (dataset read/write: query, update, GSP read/write, SHACL; no `/$/**` admin access)
    * `ro_user` / `change-me` (dataset read-only: query, GSP read, SHACL validation)
* Console and structured JSON logging via log4j2 (`Console` plain text and `ConsoleJson` single-line JSON)
* Security defaults:
    * Read-only root filesystem (`--read-only`)
    * Non-privileged user `fuseki` (UID 10001, GID 10001)
    * `/fuseki/data` and `/fuseki/run` writable; `/tmp` on `tmpfs`

## Documentation

| Document                                                       | Contents                                                                     |
|----------------------------------------------------------------|------------------------------------------------------------------------------|
| [docs/architecture/overview.md](docs/architecture/overview.md) | Technology stack, security model, environment variables, API endpoints       |
| [docs/development/guide.md](docs/development/guide.md)         | Project structure, build/run workflows, pre-commit hooks, CI pipeline        |
| [docs/operations/operations.md](docs/operations/operations.md) | Health checks, logging, backup/restore, authentication, hardening, CLI tools |
| [docs/operations/runbook.md](docs/operations/runbook.md)       | Step-by-step local setup, verification commands, troubleshooting             |
| [docs/ROADMAP.md](docs/ROADMAP.md)                             | Feature status, horizons, and linked GitHub issues                           |
| [CHANGELOG.md](CHANGELOG.md)                                   | Version history (Keep a Changelog)                                           |
| [CONTRIBUTING.md](CONTRIBUTING.md)                             | Contribution rules, branch naming, commit conventions                        |

---

## Quickstart

Run an image built from source (or pulled from your own registry `<your-registry>/pgfuseki:<tag>`) with a persistent
data volume, read-only root filesystem, and a custom `shiro.ini`:

```bash
podman run -d \
  --name fuseki \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -p 3030:3030 \
  -v fuseki-data:/fuseki/data \
  -v /path/to/custom/config:/fuseki/config:ro \
  pgfuseki:<tag>
```

Replace `podman` with `docker` and `<tag>` with your built or released image tag (e.g., `0.1.17` / `latest` for a
tagged release, or the `0.1.17-<sha>` tag produced by a local dev build). For local development with the shipped
default credentials, pass `-e ALLOW_DEFAULT_CREDENTIALS=true` (or use `uv run pgfuseki dev create` below).

## Build from Source

Development tooling uses [`uv`](https://docs.astral.sh/uv/) and the repo-local Python CLI (`pgfuseki`, short alias
`pgf`). Running `uv sync --group dev` installs both into `.venv/bin/`; activate with `source .venv/bin/activate` to
run `pgf` / `pgfuseki` directly without `uv run` (or run `uv run pgf ...` / `uv run pgfuseki ...`).

Builds are deterministic by default: `FUSEKI_VERSION` and both Apache SHA-512 checksums are pinned in
[fuseki-versions.env](fuseki-versions.env) (mirrored in [Dockerfile](Dockerfile), with automatic
`archive.apache.org` fallback). `pgf image build` tags clean `v<version>` release checkouts as
`pgfuseki:<version>` (and updates `pgfuseki:latest`), while untagged commits and dirty worktrees are tagged
`pgfuseki:<version>-<sha>[-dirty]` without overwriting `:latest`. Check or bump the pinned Jena/Fuseki release with
`pgf jena check` and `pgf jena bump [latest|<x.y.z>]`. Optional corporate proxy CA certificates go into `certs/` as
PEM `.crt` files before building.

```bash
uv sync --group dev
source .venv/bin/activate
pgf help
pgf image build
```

## Run Locally

```bash
pgf dev create
```

Verify it is awake:

```bash
pgf ping
```

---

## Tests

**Offline smoke & unit checks** (repository files, config syntax, `entrypoint.sh` POSIX syntax, Python CLI modules):

```bash
uv run pytest -v
```

**Container integration checks** (OCI contract, RBAC & fail-closed credentials, SPARQL query/update, graph isolation,
Lucene `text`/`text_long`, GSP, SHACL, persistence, offline Jena CLI, config override, `ConsoleJson` exceptions):

```bash
uv run pytest -m integration -v
```

## Acknowledgements

A big thank you to the creators and maintainers of
[SemanticComputing/fuseki-docker](https://github.com/SemanticComputing/fuseki-docker). It inspired this repository and
served me as my first working RDF database image when I got into this in 2020!
