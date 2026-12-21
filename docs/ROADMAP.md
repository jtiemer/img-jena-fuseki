# Roadmap

Current capabilities and planned work for the `pgfuseki` container image and its repository tooling.
GitHub Issues are the source of truth for execution tracking; this document summarizes the trajectory.

## Status Legend

- **Done** — Implemented and verified in CI.
- **Next** — High-priority near-term work with active issues.
- **Planned** — Scoped backlog items tracked as GitHub issues.
- **Exploratory** — Longer-term ideas or spikes needing design validation.

---

## Capability Matrix

| Area | Capability | Status | Issue(s) |
|---|---|---|---|
| **Build & Runtime** | Multi-stage `alpine:3.25` + custom minimal JRE (`jlink`/`jdeps`, ~171 MB) | Done | — |
| | Deterministic pinned `FUSEKI_VERSION` + SHA-512 checksums (`archive.apache.org` fallback) | Done | `#66`, `#103` |
| | Weekly upstream Jena/Fuseki release & OSV.dev advisory monitoring (`pgfuseki jena check\|bump`) | Done | `#103` |
| | Optional corporate CA injection (Stage 1 OS, custom JRE `cacerts`, Stage 2 OS) | Done | — |
| | Hardened non-root runtime (`UID/GID 10001:10001`, `--read-only`, `tmpfs`) | Done | — |
| | Container-aware JVM memory defaults, `HEALTHCHECK`, OCI labels, digest pinning | Done | `#71` |
| | Safe `DATASET_NAME` runtime expansion in `entrypoint.sh` (`--read-only` compatible) | Done | `#27` |
| | `jlink`/`jdeps` flag modernization (`--compress=zip-6`, `--multi-release`, prune `java.desktop`) | Planned | `#72` |
| **RDF & Search** | TDB2 persistence + Lucene fulltext (`text`, `text_long`) + SHACL + GSP (`/get`, `/data`) | Done | — |
| | Bundled Apache Jena CLI tools (`tdb2.*`) + lock-safe dev CLI wrappers | Done | — |
| | Custom Lucene analyzers, predicate mappings & dataset scaffolding | Planned | — |
| | Graph-level / triple-level access control evaluation | Exploratory | `#30` |
| **Auth & Security** | Apache Shiro 3-role RBAC (`admin`, `rw_user`, `ro_user`) | Done | `#64`, `#113` |
| | Salted `PasswordMatcher` (`$shiro1$` / `$shiro2$`) + fail-closed default guard | Done | — |
| | Native TLS/HTTPS listener in Fuseki entrypoint | Next | `#18` |
| | Enterprise SSO (Azure AD / Entra ID via Shiro OIDC/SAML) | Planned | `#29` |
| **Observability** | Single-line `ConsoleJson` logging (including JSON-encoded Java exceptions) | Done | — |
| | Prometheus metrics / external observability integration | Planned | — |
| **Data Operations** | Transaction-safe backup & atomic restore (`tdb2.tdbbackup` / Admin API + Lucene rebuild) | Next | `#31`, `#32` |
| | Automated backup retention pruning & offsite cloud upload (Azure Blob / ADLS) | Planned | `#33`, `#34` |
| **DevEx & Testing** | Repo-local Python dev CLI (`uv run pgfuseki`) replacing dev Bash scripts | Done | — |
| | Pure `pytest` offline smoke + container integration suites + capability coverage | Done | — |
| | Checksum-verified Trivy CVE/config scans, Gitleaks history scan, SHA-pinned CI | Done | — |
| | Native `linux/amd64` + `linux/arm64` multi-arch build/scan/integration & Python 3.14/3.15 CI matrices | Done | `#119`, `#121` |
| | Performance & stress benchmarks | Exploratory | — |
| **Production & Release** | Immutable multi-arch GHCR release publishing, SLSA provenance, & `SECURITY.md` | Done | `#126` |
| | Fork-friendly production deployment templates & scheduled rollout guides | Next | `#91` |
| | SBOM generation (Syft/CycloneDX) & Cosign attestation spike | Planned | `#15` |
| | High availability / replication strategy | Exploratory | — |
| **Documentation** | Architecture overview, dev guide, operations guide, runbook, changelog, roadmap | Done | `#75`, `#76` |
| | Architecture Decision Records (ADRs) | Exploratory | — |

---

## Horizon Breakdown

### Next (Active Focus)

1. **`jlink` / `jdeps` Flag Modernization (`#72`)**
   - Clean up legacy `--compress=2` / `--multi-release` flags and prune unnecessary JDK modules where safe.
2. **Transaction-Safe Backup & Restore (`#31`, `#32`)**
   - Build a clean, from-scratch transactional backup/restore flow using Fuseki's Admin API (`POST /$/backup/default`)
     or offline `tdb2.tdbbackup` against named volumes, with atomic clean-directory swap and Lucene index rebuild.
3. **Production Deployment Templates & Automated Rollouts (`#91`)**
   - Build on the parameterized multi-arch registry publish pipeline (`#126`) by shipping adaptable deployment
     templates (Compose / Podman Quadlet / Kubernetes StatefulSet) with scheduled update checks and configurable
     rollout strategies.
4. **TLS/HTTPS Transport (`#18`)**
   - Support native TLS termination inside Fuseki (or documented reverse-proxy patterns) as a prerequisite for
     enterprise SSO (`#29`).

### Planned

- **Enterprise Identity (`#29`)**: Azure AD / Entra ID OIDC or SAML integration in Shiro.
- **Backup Lifecycle & Offsite Storage (`#33`, `#34`)**: Retention pruning and stream-compressed cloud uploads.
- **Supply-Chain Provenance (`#15`)**: CycloneDX/SPDX SBOM generation and Cosign signing/attestation.
- **Dataset & Lucene Scaffolding**: Guided generation of custom `config.ttl` Lucene analyzers, predicates, and
  multi-dataset definitions from a target ontology.

### Exploratory

- **Graph-Level ACLs (`#30`)**: Evaluating whether per-graph authorization belongs in Fuseki or the application layer.
- **Observability Integrations**: Prometheus exporter switches and lightweight log/metrics companions.
- **High Availability & Benchmarks**: Read-replica / failover patterns and repeatable ingestion/query benchmarks.
- **ADRs**: Lightweight Architecture Decision Records for key trade-offs (custom JRE, TDB2 locking, Shiro RBAC).
