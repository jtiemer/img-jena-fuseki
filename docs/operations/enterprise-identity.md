# Enterprise Identity Guide (Azure Entra ID, AWS Cognito, OIDC JWT & Proxy Headers)

Step-by-step, copy-pasteable guide for configuring dynamic enterprise authentication and group-based RBAC in `pgfuseki`
using Apache Shiro `2.2.1` — with **zero static users** in `shiro.ini` and **zero container restarts** when users join
or leave groups.

For architecture diagrams and threat model, see
[ADR-002: TLS, DMZ Reverse Proxy & Enterprise Identity](../architecture/002-tls-and-identity.md).
---

## Default Behavior (Zero-Magic Local Dev)

If you do **not** set `AUTH_MODE`, `pgfuseki` runs in **`AUTH_MODE=basic`** (HTTP Basic Auth via `IniRealm` + `default`
dataset). Enterprise SSO is strictly opt-in.

---

## Choosing an `AUTH_MODE`

| `AUTH_MODE` | How Users Authenticate | Best For |
|---|---|---|
| `basic` *(default)* | Salted `shiro.ini` `[users]` (`IniRealm`) | Local development or simple standalone deployments. |
| **`jwt`** *(recommended)* | Signed `Authorization: Bearer <JWT>` validated inside Fuseki against IdP JWKS | **Azure Entra ID**, **AWS Cognito**, **Keycloak**, **Okta**. Zero-trust: works behind any TLS proxy or direct HTTPS without trusting mutable HTTP headers. |
| **`proxy-header`** | Identity headers injected by an upstream auth gateway (`X-MS-CLIENT-PRINCIPAL` or `X-Forwarded-User` + `X-Forwarded-Groups`) | **Azure App Service / Container Apps EasyAuth**, **Azure APIM**, **`oauth2-proxy`**, **Envoy `ext_authz`**. |
| **`jwt+basic`** | Accepts Bearer JWT **or** Basic Auth (`shiro.ini`) | Enterprise SSO for humans/apps + dedicated `backup_user` Basic Auth on `/*/get` or break-glass `admin`. |
| **`proxy-header+basic`** | Accepts proxy identity headers **or** Basic Auth | Proxy-authenticated humans + local `backup_user` / break-glass `admin`. |

---

## Complete Environment Variable Reference

### Common Role Mapping (Used by `jwt` and `proxy-header`)

Map IdP group IDs or App Role names (comma-separated) to Fuseki's 4 Shiro roles:

| Variable | Fuseki Permissions Granted |
|---|---|
| `AUTH_ROLE_MAP_ADMIN` | `*` (full server admin `/$/**` + all dataset operations) |
| `AUTH_ROLE_MAP_WRITE` | `sparql:query`, `sparql:update`, `gsp:read`, `gsp:write`, `shacl:validate` |
| `AUTH_ROLE_MAP_READ` | `sparql:query`, `gsp:read`, `shacl:validate` |
| `AUTH_ROLE_MAP_BACKUP` | `gsp:read` (`/*/get` only — MVCC N-Quads streaming backup) |

> **Fail-closed guarantee:** A legitimate corporate user whose token/headers match **none** of the 4 mappings receives
> zero roles and gets **`403 Forbidden`** on every protected endpoint.

### JWT Mode (`AUTH_MODE=jwt` or `jwt+basic`)

| Variable | Default | Required? | Notes |
|---|---|---|---|
| `JWT_JWKS_URL` | *(unset)* | **Yes** | IdP JWKS endpoint (`https://...` or `file:///path` for air-gapped environments). Supports `RS256` and `ES256`; explicitly rejects `alg: none` and `HS256`. |
| `JWT_ISSUER` | *(unset)* | **Yes** | Exact expected `iss` claim. |
| `JWT_AUDIENCE` | *(unset)* | **Yes** | Expected `aud` claim (matches string or JSON array `aud`). |
| `JWT_PRINCIPAL_CLAIM` | `sub` | No | Claim used as principal name (falls back to `oid`, then `preferred_username`). |
| `JWT_GROUPS_CLAIM` | `roles` | No | Claim holding group/role names (array or delimited string). Use `roles` for Entra ID App Roles, `groups` for Security Groups, `cognito:groups` for AWS Cognito. |
| `JWT_CLOCK_SKEW_SECONDS` | `60` | No | Allowed `exp`/`nbf` clock skew in seconds. |
| `JWT_JWKS_CACHE_TTL_SECONDS` | `300` | No | JWKS key cache TTL; automatically re-fetches once on unknown `kid` for seamless key rotation. |

### Proxy-Header Mode (`AUTH_MODE=proxy-header` or `proxy-header+basic`)

| Variable | Default | Notes |
|---|---|---|
| `PROXY_USER_HEADER` | `X-Forwarded-User` | Header containing authenticated username/subject. |
| `PROXY_GROUPS_HEADER` | `X-Forwarded-Groups` | Comma- or semicolon-separated group/role names. |
| `PROXY_EASYAUTH_HEADER` | `X-MS-CLIENT-PRINCIPAL` | Azure App Service / Container Apps EasyAuth base64-encoded JSON principal header. |
| `PROXY_EASYAUTH_GROUPS_CLAIM` | `roles` | Claim type inside EasyAuth `claims[]` array to extract as groups. |
| `PROXY_AUTH_SHARED_SECRET_FILE` / `PROXY_AUTH_SHARED_SECRET` | *(unset)* | Shared secret verified in constant time against `PROXY_AUTH_SHARED_SECRET_HEADER` (default `X-Proxy-Auth-Secret`). |
| `ALLOW_UNAUTHENTICATED_PROXY_HEADERS` | `false` | Fail-closed opt-in for strictly VLAN-isolated DMZs without mTLS or shared secret. |

---

## Walkthrough 1: Azure Entra ID (Bearer JWT — Recommended)

### Step 1: Configure Entra ID App Registration
1. In **Microsoft Entra admin center → App registrations → New registration**, create an app (e.g. `pgfuseki-prod`).
2. Under **Expose an API**, set an **Application ID URI** (e.g. `api://pgfuseki-prod`) — this is your `JWT_AUDIENCE`.
3. Under **App roles**, create 4 roles (preferred over raw Security Groups because **App Roles never hit Entra ID's
   200-group overage limit**!):
   - `Fuseki.Admin`, `Fuseki.Write`, `Fuseki.Read`, `Fuseki.Backup`
4. Under **Enterprise applications → `pgfuseki-prod` → Users and groups**, assign your Entra ID Security Groups to those
   App Roles.

### Step 2: Run `pgfuseki` with `AUTH_MODE=jwt` (or `jwt+basic` for local `backup_user`)

```bash
TENANT_ID="<your-azure-tenant-guid>"

podman run -d --name fuseki-dmz \
  --network fuseki-dmz \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -e TRUST_PROXY_HEADERS=true \
  -e AUTH_MODE=jwt \
  -e JWT_JWKS_URL="https://login.microsoftonline.com/${TENANT_ID}/discovery/v2.0/keys" \
  -e JWT_ISSUER="https://login.microsoftonline.com/${TENANT_ID}/v2.0" \
  -e JWT_AUDIENCE="api://pgfuseki-prod" \
  -e JWT_GROUPS_CLAIM="roles" \
  -e AUTH_ROLE_MAP_ADMIN="Fuseki.Admin" \
  -e AUTH_ROLE_MAP_WRITE="Fuseki.Write" \
  -e AUTH_ROLE_MAP_READ="Fuseki.Read" \
  -e AUTH_ROLE_MAP_BACKUP="Fuseki.Backup" \
  -v fuseki-data:/fuseki/data \
  ghcr.io/jtiemer/pgfuseki:0.2.0
```

*(Using Security Group GUIDs instead of App Roles? Set `JWT_GROUPS_CLAIM=groups` and put the comma-separated Entra group
Object IDs in `AUTH_ROLE_MAP_*`.)*

---

## Walkthrough 2: AWS Cognito (`cognito:groups`)

```bash
REGION="eu-central-1"
POOL_ID="eu-central-1_XXXXXXXXX"
APP_CLIENT_ID="<cognito-app-client-id>"

podman run -d --name fuseki-dmz \
  --network fuseki-dmz \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -e TRUST_PROXY_HEADERS=true \
  -e AUTH_MODE=jwt \
  -e JWT_JWKS_URL="https://cognito-idp.${REGION}.amazonaws.com/${POOL_ID}/.well-known/jwks.json" \
  -e JWT_ISSUER="https://cognito-idp.${REGION}.amazonaws.com/${POOL_ID}" \
  -e JWT_AUDIENCE="${APP_CLIENT_ID}" \
  -e JWT_GROUPS_CLAIM="cognito:groups" \
  -e AUTH_ROLE_MAP_ADMIN="fuseki-admins" \
  -e AUTH_ROLE_MAP_WRITE="fuseki-writers" \
  -e AUTH_ROLE_MAP_READ="fuseki-readers" \
  -e AUTH_ROLE_MAP_BACKUP="fuseki-backups" \
  -v fuseki-data:/fuseki/data \
  ghcr.io/jtiemer/pgfuseki:0.2.0
```

---

## Walkthrough 3: Proxy-Injected Identity Headers (Azure EasyAuth / `oauth2-proxy` / APIM)

`AUTH_MODE=proxy-header` **fails closed** unless you configure at least one of:
1. **mTLS (`TLS_CLIENT_AUTH=need`, Mode C — recommended)**: only your reverse proxy holding a CA-signed client cert can
   connect.
2. **Shared proxy secret (`PROXY_AUTH_SHARED_SECRET_FILE`)**: proxy strips any external `X-Proxy-Auth-Secret` header
   and injects the secret before forwarding.
3. **VLAN-isolated DMZ opt-in (`ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true`)**: for strictly firewalled VLANs.

Example with **Mode C mTLS + Caddy** (works with both `X-Forwarded-User`/`X-Forwarded-Groups` and Azure EasyAuth
`X-MS-CLIENT-PRINCIPAL`):

```bash
podman run -d --name fuseki-dmz \
  --network fuseki-dmz \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -e ENABLE_TLS=true \
  -e TLS_CERT_PATH=/fuseki/tls/server.crt \
  -e TLS_KEY_PATH=/fuseki/tls/server.key \
  -e TLS_CLIENT_AUTH=need \
  -e TLS_CLIENT_CA_PATH=/fuseki/tls/ca.crt \
  -e TRUST_PROXY_HEADERS=true \
  -e AUTH_MODE=proxy-header \
  -e AUTH_ROLE_MAP_ADMIN="Fuseki.Admin" \
  -e AUTH_ROLE_MAP_WRITE="Fuseki.Write" \
  -e AUTH_ROLE_MAP_READ="Fuseki.Read" \
  -e AUTH_ROLE_MAP_BACKUP="Fuseki.Backup" \
  -v ./tls:/fuseki/tls:ro \
  -v fuseki-data:/fuseki/data \
  ghcr.io/jtiemer/pgfuseki:0.2.0
```

---

## Troubleshooting

- **`401 Unauthorized` in `jwt` mode**: Check `JWT_ISSUER` (v2.0 Entra ID uses `https://login.microsoftonline.com/<tid>/v2.0`, v1.0 uses `https://sts.windows.net/<tid>/`), `JWT_AUDIENCE`, token `exp`, and that the token uses `RS256`/`ES256`.
- **`403 Forbidden` with a valid JWT**: The user authenticated successfully, but none of their `JWT_GROUPS_CLAIM` values matched `AUTH_ROLE_MAP_*`. Inspect the decoded JWT payload to verify the exact claim name and values.
- **Startup error `AUTH_MODE='proxy-header' requires TLS_CLIENT_AUTH=need...`**: Configure mTLS, `PROXY_AUTH_SHARED_SECRET_FILE`, or explicitly acknowledge VLAN isolation via `ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true`.
