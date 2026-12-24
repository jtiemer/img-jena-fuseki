<p align="center">
  <img src="docs/assets/banner.webp" alt="perfectly good fuseki" width="100%">
</p>

[![CI/CD Pipeline](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/ci.yml)
[![Upstream Jena Check](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/jena-update-check.yml/badge.svg)](https://github.com/jtiemer/perfectly-good-fuseki/actions/workflows/jena-update-check.yml)
[![Release](https://img.shields.io/github/v/release/jtiemer/perfectly-good-fuseki)](https://github.com/jtiemer/perfectly-good-fuseki/releases)
[![Fuseki](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjtiemer%2Fperfectly-good-fuseki%2Fmain%2Ffuseki-versions.env&search=FUSEKI_VERSION%3D%28%5B0-9.%5D%2B%29&replace=%241&label=Fuseki&color=blue)](fuseki-versions.env)
[![Python](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjtiemer%2Fperfectly-good-fuseki%2Fmain%2Fpyproject.toml&query=%24.project.requires-python&label=Python&color=3776AB)](pyproject.toml)
[![License](https://img.shields.io/github/license/jtiemer/perfectly-good-fuseki)](LICENSE)

> **It wears a shirt and a tie. Clearly, it must be enterprise-grade!**
>
> Is this the best Fuseki image since sliced bread? No. Can it tie its own shoelaces? Also no. Does it look respectable
> with its shirt and tie? Strictly speaking, no, but to the casual observer it will totally pass as a professional,
> enterprise-grade container image.

---

A container image packaging [Apache Jena/Fuseki](https://jena.apache.org/documentation/fuseki2/index.html) with
embedded Lucene fulltext search, Apache Shiro authentication, Apache Jena CLI tools, and persistent TDB2 storage.
Compatible with Docker and Podman. Preconfigured for immediate development use; production deployments override
configuration via volume mounts.

The image uses a custom minimal JRE built with `jlink`/`jdeps` on a multi-arch digest-pinned `alpine:3.25` base,
reducing the total image size to ~171 MB while retaining full Fuseki, Lucene, and Jena CLI tool functionality. Nothing
essential has been removed; the process is merely quiet between requests.

## Default Configuration

The image ships with:

* A TDB2 dataset named `default`
* Lucene fulltext search on `rdfs:label`, `skos:prefLabel`, `skos:altLabel` (field `text`) and `rdfs:comment`,
  `skos:definition` (field `text_long`)
* HTTP API endpoints (port 3030, Basic Auth required unless noted):
    * SPARQL 1.1 Query: `/default/query` (`admin`, `rw_user`, `ro_user`)
    * SPARQL 1.1 Update: `/default/update` (`admin`, `rw_user`)
    * SHACL Validation: `/default/shacl` (`admin`, `rw_user`, `ro_user`)
    * Graph Store Protocol (read-only / MVCC N-Quads export): `/default/get` (`admin`, `rw_user`, `ro_user`, `backup_user`)
    * Graph Store Protocol (read/write): `/default/data` (`admin`, `rw_user`)
    * Health Check: `/$/ping` (unauthenticated; confirms it has not ceased to be)
    * Server Info & Admin: `/$/server`, `/$/**` (`admin` only)
* Default users (`config/shiro.ini`, salted 500,000-iteration SHA-256 via Shiro `PasswordMatcher`; blocked at startup
  unless `ALLOW_DEFAULT_CREDENTIALS=true` is explicitly set for local development):
    * `admin` / `change-me` (unrestricted: server admin + dataset read/write)
    * `rw_user` / `change-me` (dataset read/write: query, update, GSP read/write, SHACL; no `/$/**` admin access)
    * `ro_user` / `change-me` (dataset read-only: query, GSP read, SHACL validation)
    * `backup_user` / `change-me` (dedicated backup role: strictly `GET /*/get` MVCC N-Quads export; denied on query, update, GSP write, SHACL, and admin)
* Console and structured JSON logging via log4j2 (`Console` plain text and `ConsoleJson` single-line JSON)
* Security & enterprise opt-ins:
    * Read-only root filesystem (`--read-only`), non-root `fuseki` (`UID/GID 10001:10001`), `/fuseki/data` persistent volume, `/fuseki/run` & `/tmp` on `tmpfs`
    * Optional native TLS/mTLS (`ENABLE_TLS=true`, port `8443`, PEM or PKCS12/JKS) & DMZ reverse-proxy support (`TRUST_PROXY_HEADERS=true`)
    * Optional enterprise SSO (`AUTH_MODE=jwt|proxy-header|jwt+basic|proxy-header+basic`) for Azure Entra ID, AWS Cognito, and Azure EasyAuth
    * Streaming backup & atomic cold restore (`pgfuseki data backup|verify|restore|prune|lifecycle-policy`) to filesystem, AWS S3 WORM, or Azure Blob / ADLS Gen2 with optional client-side AEAD encryption

## Documentation

| Document | Contents |
|---|---|
| [docs/FEATURES.md](docs/FEATURES.md) | Concise catalog of all implemented capabilities |
| [docs/architecture/overview.md](docs/architecture/overview.md) | Stack, multi-stage build, security model, endpoints, env vars, ADR index |
| [docs/architecture/001-backup-and-dr.md](docs/architecture/001-backup-and-dr.md) | ADR-001: Backup, restore, and ransomware-safe DR architecture |
| [docs/architecture/002-tls-and-identity.md](docs/architecture/002-tls-and-identity.md) | ADR-002: TLS/mTLS, DMZ reverse proxies, and Shiro enterprise identity |
| [docs/operations/operations.md](docs/operations/operations.md) | Health checks, logging, backup/restore, auth, hardening, Jena CLI tools |
| [docs/operations/tls-and-proxy.md](docs/operations/tls-and-proxy.md) | Step-by-step TLS/mTLS (PEM & PKCS12/JKS) and Caddy DMZ proxy setups |
| [docs/operations/enterprise-identity.md](docs/operations/enterprise-identity.md) | Step-by-step Azure Entra ID, AWS Cognito, EasyAuth, and hybrid Shiro SSO |
| [docs/operations/runbook.md](docs/operations/runbook.md) | Local dev setup, verification commands, data management, troubleshooting |
| [docs/development/guide.md](docs/development/guide.md) | Project structure, build/run workflows, pre-commit hooks, CI pipeline |
| [CHANGELOG.md](CHANGELOG.md) | Version history (Keep a Changelog) |
| [SECURITY.md](SECURITY.md) | Vulnerability reporting, SLSA provenance, SBOM verification, hardening |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution rules, branch naming, commit conventions |

---

## Quickstart

Pull the multi-arch (`linux/amd64`, `linux/arm64`) release image from GitHub Container Registry (or use a locally built
image) with a persistent data volume, read-only root filesystem, and a custom `shiro.ini`:

```bash
podman run -d \
  --name fuseki \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -p 3030:3030 \
  -v fuseki-data:/fuseki/data \
  -v /path/to/custom/config:/fuseki/config:ro \
  ghcr.io/jtiemer/pgfuseki:0.2
```

Replace `podman` with `docker`, and pin an exact version or digest in production (see below). For local development
with the shipped default credentials, pass `-e ALLOW_DEFAULT_CREDENTIALS=true` (or use `pgf dev create` below).

## Image Versioning & Security Updates

Pre-built multi-arch images (`linux/amd64` and `linux/arm64`) are published to
`ghcr.io/jtiemer/pgfuseki` exclusively from tagged SemVer releases (`vX.Y.Z`) after passing Python matrix checks,
checksum-verified Trivy CVE scans, and all 25 integration capability tests on both native architectures.

| Reference | Mutable? | Moves when… | Intended for |
|---|---|---|---|
| `ghcr.io/jtiemer/pgfuseki:0.2.0@sha256:...` | **Never** | Never | Production (strict supply-chain pinning) |
| `ghcr.io/jtiemer/pgfuseki:0.2.0` | **Never** | Never (1:1 with git tag `v0.2.0`) | Reproducible pinned environments |
| `ghcr.io/jtiemer/pgfuseki:0.2` | **Yes** | New patch release in `0.2.x` | Automatic CVE & patch pickups |
| `ghcr.io/jtiemer/pgfuseki:latest` | **Yes** | Every new stable (non-prerelease) tag | Quick local evaluation |

- **Immutable version tags**: once published, `:X.Y.Z` is never overwritten in place. Security updates to Alpine,
  Temurin, or Apache Jena/Fuseki ship as new SemVer **patch releases** (`0.2.1`, `0.2.2`, …), advancing `:0.2` and
  `:latest` atomically while preserving reproducibility of earlier tags.
- **SLSA build provenance & CycloneDX SBOMs**: every release image includes a signed SLSA provenance attestation
  (multi-arch digest) and per-arch CycloneDX JSON SBOM attestations (`actions/attest-sbom`, also attached as release
  assets) verifiable via `gh attestation verify oci://ghcr.io/jtiemer/pgfuseki:<version> --owner jtiemer`. See
  [SECURITY.md](SECURITY.md) for details and vulnerability reporting.

## Build from Source

Development tooling uses [`uv`](https://docs.astral.sh/uv/) and the repo-local Python CLI (`pgfuseki`, short alias
`pgf`). Running `uv sync --group dev` installs both into `.venv/bin/`; activate with `source .venv/bin/activate` to
run `pgf` / `pgfuseki` directly without `uv run` (or run `uv run pgf ...` / `uv run pgfuseki ...`).

Upstream artifacts are integrity-pinned by default: base images are pinned by multi-arch `@sha256` digest in
[Dockerfile](Dockerfile), and `FUSEKI_VERSION` plus both Apache SHA-512 checksums are pinned in
[fuseki-versions.env](fuseki-versions.env) (with automatic `archive.apache.org` fallback). Alpine `apk` packages
resolve from the pinned Alpine minor release at build time so rebuilds pick up OS security updates; pin published
images by `@sha256` digest in production for bit-for-bit reproducibility. `pgf image build` tags clean `v<version>`
release checkouts as `pgfuseki:<version>` (and updates `pgfuseki:latest`), while untagged commits and dirty worktrees
are tagged `pgfuseki:<version>-<sha>[-dirty]` without overwriting `:latest`. Check or bump the pinned Jena/Fuseki
release with `pgf jena check` and `pgf jena bump [latest|<x.y.z>]`. Optional corporate proxy CA certificates go into
`certs/` as PEM `.crt` files before building.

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

**Container integration checks** (25 capabilities: OCI contract, 4-role RBAC & fail-closed credentials, SPARQL,
Lucene, GSP, SHACL, persistence, offline Jena CLI, `ConsoleJson`, streaming backup/restore DR, S3 WORM + KMS via
`moto`, Azure Blob + X25519 via `azurite`, 3-topology TLS/mTLS Caddy DMZ, and enterprise JWT/EasyAuth Shiro RBAC):

```bash
uv run pytest -m integration -v
```

## Acknowledgements

A big thank you to the creators and maintainers of
[SemanticComputing/fuseki-docker](https://github.com/SemanticComputing/fuseki-docker). It inspired this repository and
served me as my first working RDF database image when I got into this in 2020!
