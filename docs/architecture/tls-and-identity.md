# ADR: Transport Security (TLS/mTLS), DMZ Reverse-Proxy Topology, and Enterprise Identity in Apache Shiro

- **Status**: Accepted (Epic `#8`, Issues `#18` and `#29`)
- **Date**: 2026-12-22
- **Target Runtime**: `pgfuseki` (`v0.2.0+`, Apache Jena Fuseki `6.4.0`, Jetty `12` / Jakarta EE `11`, Apache Shiro `2.2.1`)

---

## Context

`pgfuseki` ships as a hardened, `--read-only`, non-root (`10001:10001`) container image serving Apache Jena Fuseki with
Apache Shiro 4-role HTTP Basic RBAC (`admin`, `rw_user`, `ro_user`, `backup_user`) over plaintext HTTP (`:3030`).

Enterprise deployments require two tightly coupled security capabilities without breaking simple local development:
1. **Transport Security & DMZ Topology Support (`#18`)**:
   - Standalone deployments without an external proxy must terminate TLS/HTTPS directly inside Fuseki (`:8443`),
     supporting both standard Java keystores (PKCS12/JKS) and standard PEM certificate/key pairs (Let's Encrypt,
     cert-manager, Azure Key Vault CSI, corporate PKI).
   - Enterprise DMZ deployments behind a TLS-terminating reverse proxy (Caddy, NGINX, Envoy, Kubernetes Ingress, Azure
     Application Gateway, AWS ALB) must correctly honor `X-Forwarded-Proto` / `X-Forwarded-Host` / `X-Forwarded-For`
     only when explicitly opted in, and support optional **end-to-end TLS / mutual TLS (mTLS)** between proxy and
     Fuseki.
2. **Dynamic Enterprise Identity (`#29`)**:
   - Organizations manage user lifecycle and group membership in a centralized Identity Provider (Azure Entra ID, AWS
     Cognito, Keycloak, Okta) — not static `[users]` lines in `shiro.ini`.
   - The Fuseki container must authenticate users dynamically at request time and map IdP group/role claims to Fuseki's
     Shiro roles (`admin`, `write`, `read`, `backup`) without knowing individual users at container startup.

### Core Principle: Explicit Opt-In, Zero-Magic Defaults

Out of the box, `pgfuseki` remains **HTTP (`:3030`) + Shiro HTTP Basic Auth (`IniRealm`)** with the fail-closed
`ALLOW_DEFAULT_CREDENTIALS=false` startup guard. TLS certificates, proxy header trust, and enterprise identity modes
never "fall from the sky" — every layer is explicitly chosen and configured by the operator, and fails closed on
missing or inconsistent configuration.

---

## Empirical Runtime Facts (`pgfuseki` / Fuseki `6.4.0`)

Verified directly against `fuseki-server.jar` in `pgfuseki:0.2.0`:
- **Fuseki CLI**: supports `--jetty=FILE` (arbitrary Jetty 12 XML configuration) in addition to `--https=CONF` /
  `--httpsPort=NUM`. Using `--jetty=/fuseki/run/jetty.xml` (generated on `tmpfs` by `entrypoint.sh` or overridden via
  `/fuseki/config/jetty.xml`) unlocks full control over connectors, TLS 1.2/1.3 protocol allowlists, optional mTLS
  (`NeedClientAuth` / `WantClientAuth`), disabling plaintext `:3030` when TLS is active, and registering
  `org.eclipse.jetty.server.ForwardedRequestCustomizer`.
- **Jetty 12**: `org.eclipse.jetty.server.ForwardedRequestCustomizer` is bundled inside `fuseki-server.jar`.
- **Apache Shiro `2.2.1` (Jakarta EE 11)**: `BearerHttpAuthenticationFilter` (`authcBearer`), `BearerToken`, and
  `AuthorizingRealm` are bundled inside `fuseki-server.jar`. No third-party OIDC wrapper (`buji-pac4j`) is bundled,
  avoiding fragile Jakarta EE 11 / Shiro 2 version skew across Jena upgrades.
- **Custom JRE**: Stage 1 `jlink` already bundles `jdk.crypto.ec`, enabling modern RSA and ECDSA TLS 1.2/1.3 handshakes.
  Adding `openssl` to Alpine Stage 2 allows `entrypoint.sh` to convert mounted PEM (`tls.crt` + `tls.key` + optional
  chain) into an ephemeral `0600` PKCS12 keystore on `/fuseki/run` `tmpfs` at boot — 100% compatible with `--read-only`.

---

## Architecture Decisions

### 1. Three Supported Deployment Topologies (`#18`)

```mermaid
flowchart LR
    subgraph ModeA["Mode A: Direct Native TLS (standalone / air-gapped)"]
        CA[Client / Backup Runner] -->|"HTTPS :8443"| FA["pgfuseki Jetty TLS<br/>ENABLE_TLS=true<br/>TRUST_PROXY_HEADERS=false"]
    end

    subgraph ModeB["Mode B: DMZ Reverse Proxy (TLS termination at edge)"]
        CB[Client / IdP] -->|"HTTPS :443"| PB["Reverse Proxy (Caddy / NGINX / Ingress)<br/>Terminates TLS, strips & sets X-Forwarded-*"]
        PB -->|"DMZ --internal HTTP :3030"| FB["pgfuseki<br/>ENABLE_TLS=false<br/>TRUST_PROXY_HEADERS=true"]
    end

    subgraph ModeC["Mode C: End-to-End TLS / mTLS in DMZ (regulated / zero-trust)"]
        CC[Client / IdP] -->|"HTTPS :443"| PC["Reverse Proxy (Caddy / Envoy / Ingress)<br/>Presents client cert (mTLS)"]
        PC -->|"DMZ --internal HTTPS/mTLS :8443"| FC["pgfuseki Jetty TLS + mTLS<br/>ENABLE_TLS=true, TLS_CLIENT_AUTH=need<br/>TRUST_PROXY_HEADERS=true"]
    end
```

Two orthogonal, fail-closed switches govern transport behavior:

| Env Var | Default | Behavior |
|---|---|---|
| `ENABLE_TLS` | `false` | `true` enables Jetty HTTPS on `TLS_PORT` (default `8443`), enforces TLS 1.2/1.3, and closes plaintext `:3030` (unless `TLS_ALLOW_HTTP=true` is explicitly set). |
| `TLS_PORT` | `8443` | HTTPS listener port when `ENABLE_TLS=true`. |
| `TLS_KEYSTORE_PATH` | *(unset)* | Path to mounted PKCS12 (`.p12`/`.pfx`) or JKS (`.jks`) keystore (`:ro`). |
| `TLS_KEYSTORE_PASSWORD_FILE` / `TLS_KEYSTORE_PASSWORD` | *(unset)* | Keystore password (file preferred for K8s/Podman secrets). Required with `TLS_KEYSTORE_PATH`. |
| `TLS_CERT_PATH` + `TLS_KEY_PATH` | *(unset)* | Alternative to keystore: mounted PEM certificate (or fullchain) + private key (`:ro`). Converted to an ephemeral `0600` PKCS12 in `/fuseki/run` `tmpfs` at startup via `openssl`. |
| `TLS_CLIENT_AUTH` | `none` | Optional mTLS mode: `none`, `want`, or `need` (requires `TLS_CLIENT_CA_PATH` PEM or `TLS_TRUSTSTORE_PATH` + password). |
| `TRUST_PROXY_HEADERS` | `false` | `true` registers Jetty `ForwardedRequestCustomizer` so `HttpServletRequest.getScheme()` / `getServerName()` / `getServerPort()` / `getRemoteAddr()` reflect upstream proxy `X-Forwarded-*` headers. |
| `FUSEKI_JETTY_CONFIG` | `/fuseki/config/jetty.xml` | Optional user-mounted Jetty XML; if present, overrides generated `/fuseki/run/jetty.xml`. |

**Fail-closed startup invariants:**
- `ENABLE_TLS=true` without either (`TLS_KEYSTORE_PATH` + password) or (`TLS_CERT_PATH` + `TLS_KEY_PATH`) exits non-zero.
- Specifying both keystore and PEM inputs simultaneously exits non-zero (unambiguous configuration).
- `TLS_CLIENT_AUTH=need|want` without `TLS_CLIENT_CA_PATH` or `TLS_TRUSTSTORE_PATH` exits non-zero.
- `HEALTHCHECK` runs `/usr/local/bin/healthcheck.sh`, probing `https://127.0.0.1:${TLS_PORT}/$/ping` when
  `ENABLE_TLS=true` and `http://127.0.0.1:3030/$/ping` when `ENABLE_TLS=false`.

---

### 2. Dynamic Enterprise Identity in Apache Shiro 2.2.1 (`#29`)

#### Why Zero Static Users Are Needed
In Apache Shiro, static `[users]` entries exist **only** because the default configuration uses `IniRealm`. Shiro's
core architecture decouples **Request Filter → `AuthenticationToken` → `AuthorizingRealm` → Roles/Permissions**:

```mermaid
sequenceDiagram
    participant U as User / App (Alice)
    participant IdP as Azure Entra ID / AWS Cognito
    participant P as DMZ Reverse Proxy (Caddy)
    participant S as pgfuseki (Jetty 12 + Shiro 2.2.1)

    U->>IdP: Authenticate (OIDC / Client Credentials)
    IdP-->>U: Signed JWT (sub=alice, roles=[Fuseki.Write])
    U->>P: HTTPS :443 + Authorization: Bearer <JWT>
    P->>S: DMZ HTTP or mTLS + Bearer <JWT> + X-Forwarded-*
    S->>S: BearerHttpAuthenticationFilter -> BearerToken
    S->>S: JwtAuthorizingRealm validates RS256/ES256 sig (cached JWKS), iss, aud, exp, nbf
    S->>S: Dynamic mapping: Fuseki.Write -> Shiro role 'write'
    S->>S: [roles] write -> perms[sparql:query, sparql:update, gsp:read, gsp:write, shacl:validate]
    S-->>P: 200 OK (401 invalid/expired token, 403 unmapped group)
```

When Alice is added to or removed from an Entra ID group / App Role or AWS Cognito group, her next token reflects the
change immediately — **zero `shiro.ini` edits, zero container restarts**.

#### Configurable Authentication Modes (`#29`)

Operators choose the exact authentication mode via `AUTH_MODE` (default: `basic`):

| `AUTH_MODE` | Shiro Realms Active | Use Case |
|---|---|---|
| `basic` *(default)* | `IniRealm` (`authcBasic`) | Local dev, simple standalone deployments, service accounts with salted `$shiro1$`/`$shiro2$` hashes. |
| `jwt` | `JwtAuthorizingRealm` (`authcBearer`) | Recommended enterprise mode: validates signed OIDC/OAuth2 Bearer JWTs against IdP JWKS (Azure Entra ID, AWS Cognito, Keycloak, Okta). Works identically behind any TLS-terminating proxy or direct HTTPS. |
| `proxy-header` | `ProxyHeaderRealm` (`proxyAuth`) | Upstream auth gateways that terminate OIDC and inject identity headers (Azure App Service/Container Apps EasyAuth `X-MS-CLIENT-PRINCIPAL`, Azure APIM, `oauth2-proxy` `X-Forwarded-User` + `X-Forwarded-Groups`). |
| `jwt+basic` | `JwtAuthorizingRealm` + `IniRealm` | Hybrid enterprise mode: Entra ID/Cognito Bearer JWTs for humans & apps, plus optional local `backup_user` Basic Auth on `/*/get` or break-glass `admin`. |
| `proxy-header+basic` | `ProxyHeaderRealm` + `IniRealm` | Hybrid proxy-header auth + local `backup_user` / break-glass account. |

#### Group-to-Role Mapping & Azure Entra ID Group Overage Mitigation
- Operators configure claim mapping once at startup (env vars or `shiro.ini`):
  - `JWT_JWKS_URL`, `JWT_ISSUER`, `JWT_AUDIENCE`, `JWT_PRINCIPAL_CLAIM` (default `sub` / `oid` / `preferred_username`),
    `JWT_GROUPS_CLAIM` (default `roles`, configurable to `groups` or `cognito:groups`).
  - `AUTH_ROLE_MAP_ADMIN`, `AUTH_ROLE_MAP_WRITE`, `AUTH_ROLE_MAP_READ`, `AUTH_ROLE_MAP_BACKUP` (comma-separated IdP
    group IDs or App Role names).
- **Azure Entra ID >200-group overage gotcha**: When a user belongs to >200 AD groups, Entra ID omits the `"groups"`
  array from the JWT. Operators should prefer **Entra ID App Roles (`roles` claim)** or **Application-Assigned Groups**
  so the token carries only Fuseki-relevant roles and never triggers overage.
- **Unmapped users fail closed**: A valid corporate Entra ID user who belongs to *none* of the configured Fuseki groups
  receives zero Shiro roles and gets **`403 Forbidden`** on every protected endpoint.

#### Threat Model for `proxy-header` Mode (Three Explicit Trust Models)
Because HTTP headers are trivially spoofable if an untrusted client can reach Fuseki directly, `proxy-header` mode
enforces an explicit, fail-closed trust model:
1. **mTLS (`TLS_CLIENT_AUTH=need`, recommended — Mode C)**: Only a reverse proxy presenting a CA-signed client
   certificate can connect to Fuseki.
2. **Shared proxy secret (`PROXY_AUTH_SHARED_SECRET_FILE`)**: Fuseki requires a constant-time-verified secret header
   set by the reverse proxy (stripped from external clients at the edge).
3. **VLAN-isolated DMZ opt-in (`ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true`)**: For networks with strict multi-layer VLAN
   / firewall isolation where neither mTLS nor a shared header is used. Fails closed unless explicitly acknowledged
   (mirroring `ALLOW_DEFAULT_CREDENTIALS=true`).

---

## Verification Strategy (3 Authentic Security Topologies)

To verify real proxy/TLS/auth interactions without `podman-compose` vs. `docker compose` CI drift, `tests/test_integration.py`
orchestrates a **pinned multi-arch `caddy:2.11.9-alpine` reverse-proxy container** (pinned in `ci-tools.env` with a
local-first `caddy_image` fixture) bridged to `pgfuseki` over an **`--internal` container network** (zero published
Fuseki host ports in Modes B and C):

| Setup | Topology | Verified Surface |
|---|---|---|
| **Mode A** | Direct Native HTTPS (`:8443`) | PKCS12 + PEM cert loading on `--read-only` rootfs, plaintext `:3030` closed, CA verification, TLS `HEALTHCHECK`, SPARQL Query/Update, Lucene fulltext, GSP, SHACL, Shiro RBAC, streaming HTTPS `pgfuseki data backup`, fail-closed startup guards. |
| **Mode B** | Caddy HTTPS → `--internal` DMZ → Fuseki HTTP (`:3030`, `TRUST_PROXY_HEADERS=true`) | DMZ isolation (Fuseki unreachable directly from host), edge `X-Forwarded-*` stripping & forwarding, `Authorization` passthrough, SPARQL/Lucene/GSP/SHACL/RBAC, streaming HTTPS backup through Caddy. |
| **Mode C** | Caddy HTTPS → `--internal` DMZ → Fuseki HTTPS/mTLS (`:8443`, `TLS_CLIENT_AUTH=need`, `TRUST_PROXY_HEADERS=true`) | End-to-end TLS + mTLS client-cert enforcement (direct/unauthenticated client cert rejected), full SPARQL/Lucene/GSP/SHACL/RBAC & streaming HTTPS backup through Caddy. |
| **Adversarial Identity (`#29`)** | Local ephemeral OIDC/JWKS issuer + Caddy proxy across Modes A/B/C | Valid `admin`/`write`/`read`/`backup` JWTs, valid JWT with zero mapped groups (`403`), expired/wrong-aud/wrong-iss/tampered/`alg:none` JWTs (`401`), EasyAuth & `X-Forwarded-*` proxy headers with mTLS/shared-secret/VLAN opt-in, forged header rejection, hybrid `jwt+basic` mode. |

---

## Sequenced Implementation Plan

1. **Issue `#18` (Transport Security, Native TLS/mTLS & DMZ Reverse-Proxy Readiness)**:
   - Add `openssl` to Alpine Stage 2; add `/usr/local/bin/healthcheck.sh`; update `entrypoint.sh` to generate
     `/fuseki/run/jetty.xml` supporting PKCS12/JKS, PEM (`tls.crt` + `tls.key`), mTLS (`TLS_CLIENT_AUTH`), and
     `TRUST_PROXY_HEADERS` (`ForwardedRequestCustomizer`), plus custom `/fuseki/config/jetty.xml` override.
   - Pin `CADDY_VERSION=2.11.9-alpine` in `ci-tools.env`, add local-first `caddy_image` fixture, and implement the
     3-topology integration test suite (Modes A, B, C).
   - Write comprehensive, step-by-step operator guide (`docs/operations/tls-and-proxy.md`) with copy-pasteable setups for
     every topology and certificate format.
2. **Issue `#29` (Enterprise Identity — Shiro Multi-Realm JWT/OIDC & Proxy-Header Auth)**:
   - Build auditable `pgfuseki-shiro-auth.jar` in `Dockerfile` Stage 1 (`JwtAuthorizingRealm` + `ProxyHeaderRealm` +
     `ProxyHeaderAuthFilter`) wired via `AUTH_MODE` in `entrypoint.sh`.
   - Implement full legitimate + adversarial integration test suite across all 3 topologies with a local OIDC/JWKS
     issuer and Caddy proxy.
   - Write step-by-step Azure Entra ID (App Registration, App Roles vs. Security Groups, EasyAuth), AWS Cognito, and
     hybrid backup-account operator walkthroughs (`docs/operations/enterprise-identity.md`).
