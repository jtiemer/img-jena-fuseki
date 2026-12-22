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
| | `jlink`/`jdeps` flag modernization (`--compress=zip-6`, dynamic `--multi-release`, drop redundant hardcoded modules) | Done | `#72` |
| **RDF & Search** | TDB2 persistence + Lucene fulltext (`text`, `text_long`) + SHACL + GSP (`/get`, `/data`) | Done | — |
| | Bundled Apache Jena CLI tools (`tdb2.*`) + lock-safe dev CLI wrappers | Done | — |
| | Custom Lucene analyzers, predicate mappings & dataset scaffolding | Planned | — |
| | Graph-level / triple-level access control evaluation | Exploratory | `#30` |
| **Auth & Security** | Apache Shiro 4-role RBAC (`admin`, `rw_user`, `ro_user`, `backup_user`) | Done | `#64`, `#113`, `#140` |
| | Salted `PasswordMatcher` (`$shiro1$` / `$shiro2$`) + fail-closed default guard | Done | — |
| | Native TLS/HTTPS listener (`:8443`, PEM & PKCS12/JKS), optional mTLS, & DMZ proxy `ForwardedRequestCustomizer` | Done | `#18` |
| | Enterprise SSO (Azure Entra ID / AWS Cognito JWT & EasyAuth/proxy-header RBAC in Shiro 2.2.1) | Done | `#29` |
| **Observability** | Single-line `ConsoleJson` logging (including JSON-encoded Java exceptions) | Done | — |
| | Prometheus metrics / external observability integration | Planned | — |
| **Data Operations** | Backup, restore, & ransomware-safe DR architecture ADR (`docs/architecture/backup-and-dr.md`) | Done | `#139` |
| | Persistent `FUSEKI_BACKUPS` symlink (`entrypoint.sh`) & dedicated `backup_user` role | Done | `#140` |
| | Core streaming `zstd` backup/restore engine, manifests, & `filesystem` target | Done | `#141` |
| | AWS S3 target (Object Lock WORM, GFS tiers) + `motoserver/moto` CI DR drill | Done | `#142` |
| | Opt-in non-WORM retention pruning (`data prune`) & S3 Lifecycle policy JSON (`data lifecycle-policy`) | Done | `#33` |
| | Client-side streaming AEAD encryption (`x25519` hybrid & `aws-kms` envelope) + Moto S3+KMS drill | Done | `#143` |
| | Azure Blob / ADLS Gen2 target adapter (immutability, tags, block streaming, lifecycle) + Azurite CI DR drill | Done | `#34` |
| | Generic multi-cloud object storage presets (DigitalOcean Spaces, R2, B2, Hetzner, Scaleway) | Planned | `#153` |
| **DevEx & Testing** | Repo-local Python dev CLI (`uv run pgfuseki`) replacing dev Bash scripts | Done | — |
| | Pure `pytest` offline smoke + container integration suites + capability coverage | Done | — |
| | Checksum-verified Trivy CVE/config scans, Gitleaks history scan, SHA-pinned CI | Done | — |
| | Native `linux/amd64` + `linux/arm64` multi-arch build/scan/integration & Python 3.14/3.15 CI matrices | Done | `#119`, `#121` |
| | Performance & stress benchmarks | Exploratory | — |
| **Production & Release** | Immutable multi-arch GHCR release publishing, SLSA provenance, & `SECURITY.md` | Done | `#126` |
| | CycloneDX SBOM generation (Trivy) & signed OCI SBOM attestations (`actions/attest-sbom`) | Done | `#15` |
| | Fork-friendly production deployment templates & scheduled rollout guides | Next | `#91` |
| | High availability / replication strategy | Exploratory | — |
| **Documentation** | Architecture overview, dev guide, operations guide, runbook, changelog, roadmap | Done | `#75`, `#76` |
| | Architecture Decision Records (ADRs) | Exploratory | — |

---

## Horizon Breakdown

### Next (Active Focus)

1. **Transaction-Safe Backup, Restore & Ransomware-Safe DR (`#33`, `#143`, `#34`)**
   - Core engine (`#141`), `FUSEKI_BACKUPS` + `backup_user` (`#140`), and AWS S3 WORM target + Moto DR drill (`#142`)
     are complete; next follow-ons add opt-in non-WORM pruning + S3 Lifecycle templates (`#33`), client-side streaming
     AEAD encryption (`#143`), and Azure Blob / ADLS Gen2 target (`#34`).
2. **Production Deployment Templates & Automated Rollouts (`#91`)**
   - Build on the parameterized multi-arch registry publish pipeline (`#126`) by shipping adaptable deployment
     templates (Compose / Podman Quadlet / Kubernetes StatefulSet) with scheduled update checks and configurable
     rollout strategies.
3. **TLS/HTTPS Transport (`#18`)**
   - Support native TLS termination inside Fuseki (or documented reverse-proxy patterns) as a prerequisite for
     enterprise SSO (`#29`).

### Planned

- **Enterprise Identity (`#29`)**: Azure AD / Entra ID OIDC or SAML integration in Shiro.
- **Backup Lifecycle, Encryption, & Azure Storage (`#33`, `#143`, `#34`)**: Non-WORM retention pruning + S3 Lifecycle
  templates, in-flight client-side AEAD encryption (`age` / KMS), and Azure Blob / ADLS Gen2 target adapter.
- **Dataset & Lucene Scaffolding**: Guided generation of custom `config.ttl` Lucene analyzers, predicates, and
  multi-dataset definitions from a target ontology.

### Exploratory

- **Graph-Level ACLs (`#30`)**: Evaluating whether per-graph authorization belongs in Fuseki or the application layer.
- **Observability Integrations**: Prometheus exporter switches and lightweight log/metrics companions.
- **High Availability & Benchmarks**: Read-replica / failover patterns and repeatable ingestion/query benchmarks.
- **ADRs**: Lightweight Architecture Decision Records for key trade-offs (custom JRE, TDB2 locking, Shiro RBAC).
