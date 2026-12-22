# Security Policy

## Supported Versions

Container images are published exclusively from tagged SemVer releases (`vX.Y.Z`) built from multi-arch
digest-pinned base images (`eclipse-temurin:25-jdk-alpine`, `alpine:3.25`) and SHA-512-verified Apache Jena/Fuseki
release artifacts.

| Release Line | Supported |
|---|---|
| Latest minor release (`0.2.x`) | Yes |
| Older minor releases (`< 0.2.0`) | No — upgrade to the latest patch/minor release |

## Security Updates & Image Versioning Cadence

- **Existing version tags are strictly immutable**: once `ghcr.io/jtiemer/pgfuseki:X.Y.Z` is published, it is never
  overwritten in place.
- **CVE and dependency refreshes ship as SemVer patch releases**:
  - Dependabot monitors the multi-arch `@sha256` base-image digests in `Dockerfile` weekly (`fix(deps): ...`).
  - A weekly workflow (`.github/workflows/jena-update-check.yml`) monitors upstream Apache Jena/Fuseki releases and
    [OSV.dev](https://osv.dev) advisories across `jena-fuseki-server`, `jena-core`, and `jena-arq`.
  - When an OS, JRE, or Fuseki security update is merged, a new patch release (`X.Y.Z+1`) is cut, moving floating
    tags (`:X.Y`, `:latest`) forward atomically while keeping prior `:X.Y.Z` tags reproducible.
- **Production SLA note**: public images are maintained on a best-effort basis per tagged release. Production
  deployments requiring custom rebuild SLAs or internal CA certificates should fork this repository and run the
  parameterized release workflow against their own registry.

## Verifying Published Images & SBOMs

Every multi-arch release published to GHCR includes:
- A GitHub Artifact Attestation (**SLSA Build Provenance**) bound to the immutable multi-arch manifest digest.
- Per-architecture **CycloneDX JSON SBOM** attestations (inventorying Alpine packages and Apache Jena/Fuseki/Lucene
  JARs, generated via checksum-verified Trivy and attached via `actions/attest-sbom`), plus downloadable `.cdx.json`
  files and checksums (`SHA256SUMS.txt`) on the GitHub Release.

```bash
# Verify multi-arch SLSA build provenance
gh attestation verify oci://ghcr.io/jtiemer/pgfuseki:<version> \
  --owner jtiemer

# Verify per-arch CycloneDX SBOM attestation (amd64 or arm64 tag/digest)
gh attestation verify oci://ghcr.io/jtiemer/pgfuseki:<version>-amd64 \
  --owner jtiemer \
  --predicate-type https://cyclonedx.org/bom
```

## Runtime Security Hardening

- Runs as non-root `fuseki` (`UID/GID 10001:10001`).
- Designed for `--read-only` root filesystems (`/fuseki/run` and `/tmp` on `tmpfs`, `/fuseki/data` on a persistent
  volume).
- **Fail-closed default credentials**: refuses startup if `shiro.ini` contains any of the four shipped development
  hashes (`admin`, `rw_user`, `ro_user`, `backup_user`) in basic/hybrid auth modes, unless
  `ALLOW_DEFAULT_CREDENTIALS=true` is explicitly set for local development.
- **Transport & proxy hardening**: optional native Jetty 12 TLS 1.2/1.3 (`:8443`, PEM or PKCS12/JKS, closes plaintext
  `:3030`) and mTLS (`TLS_CLIENT_AUTH=need`). `TRUST_PROXY_HEADERS` defaults to `false`; `AUTH_MODE=proxy-header` fails
  closed unless mTLS, a shared proxy secret, or explicit `ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true` is configured.

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately via
[GitHub Private Vulnerability Reporting](https://github.com/jtiemer/perfectly-good-fuseki/security/advisories/new)
rather than opening a public issue.

Include:
- Affected image version/digest (`ghcr.io/jtiemer/pgfuseki@sha256:...`) or commit SHA
- Minimal reproduction steps or configuration snippet
- Potential impact and any suggested remediation

You can expect an initial acknowledgement within 5 business days and coordinated disclosure once a fix or mitigation
is verified.
