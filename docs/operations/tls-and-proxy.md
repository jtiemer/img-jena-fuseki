# TLS/HTTPS, mTLS, and DMZ Reverse-Proxy Deployment Guide

Step-by-step, copy-pasteable guide for deploying `pgfuseki` across every supported transport topology.

For architecture rationale and enterprise SSO ([enterprise-identity.md](enterprise-identity.md)), see
[ADR-002: TLS, DMZ Reverse Proxy & Enterprise Identity](../architecture/002-tls-and-identity.md).
---

## Quick Decision Table: Which Mode Do I Need?

| Topology | When to Choose It | `ENABLE_TLS` | `TLS_CLIENT_AUTH` | `TRUST_PROXY_HEADERS` | Published Fuseki Port |
|---|---|---|---|---|---|
| **Default (Local Dev)** | Local workstation / dev only (no TLS certs needed) | `false` *(default)* | `none` | `false` | `127.0.0.1:3030` |
| **Mode A: Direct Native TLS** | Standalone VM, air-gapped server, or direct HTTPS clients without an ingress proxy | `true` | `none` (or `need` for client certs) | `false` | `8443` (`:3030` closed) |
| **Mode B: DMZ Reverse Proxy (HTTPS → HTTP)** | Behind Caddy, NGINX, Kubernetes Ingress, Azure AppGW, or AWS ALB inside a private DMZ/VLAN | `false` | `none` | `true` | **None** (`--internal` DMZ only) |
| **Mode C: DMZ End-to-End TLS / mTLS** | Zero-trust / regulated environments (ISO-27001, BSI, HIPAA) requiring encrypted + proxy-authenticated traffic inside the DMZ | `true` | `need` | `true` | **None** (`--internal` DMZ only) |

> **Default behavior guarantee:** If you pass none of the TLS or proxy environment variables below, `pgfuseki` starts
> on plain HTTP (`:3030`) with Apache Shiro HTTP Basic Auth and the `default` dataset — identical to local dev.

---

## Complete Environment Variable Reference

| Variable | Default | Valid Values / Format | Notes |
|---|---|---|---|
| `ENABLE_TLS` | `false` | `true` \| `false` | Enables Jetty HTTPS (TLS 1.2 & TLS 1.3 only) and **disables plaintext `:3030`** unless `TLS_ALLOW_HTTP=true`. |
| `TLS_PORT` | `8443` | Integer `1..65535` | HTTPS port inside the container. |
| `TLS_ALLOW_HTTP` | `false` | `true` \| `false` | Opt-in only: keep `:3030` open alongside `:8443` (avoid in production). |
| `TLS_CERT_PATH` | *(unset)* | Path to PEM cert / fullchain (`:ro`) | **PEM mode** — requires `TLS_KEY_PATH`. Assembled into an ephemeral `0600` PKCS12 on `/fuseki/run` `tmpfs` via `openssl` (100% `--read-only` rootfs compatible). |
| `TLS_KEY_PATH` | *(unset)* | Path to PEM private key (`:ro`) | **PEM mode** — paired with `TLS_CERT_PATH`. |
| `TLS_CHAIN_PATH` | *(unset)* | Path to PEM intermediate chain (`:ro`) | Optional when intermediates are not bundled in `TLS_CERT_PATH`. |
| `TLS_KEYSTORE_PATH` | *(unset)* | Path to `.p12` / `.pfx` / `.jks` (`:ro`) | **Keystore mode** — mutually exclusive with PEM mode. |
| `TLS_KEYSTORE_PASSWORD_FILE` | *(unset)* | Path to secret file (`:ro`) | **Preferred** for Kubernetes/Podman secrets. Trailing newline stripped. |
| `TLS_KEYSTORE_PASSWORD` | *(unset)* | String | Env-var fallback when a secret file is not available. |
| `TLS_KEYSTORE_TYPE` | *(auto)* | `PKCS12` \| `JKS` | Auto-detected from `.jks` extension, otherwise `PKCS12`. |
| `TLS_CLIENT_AUTH` | `none` | `none` \| `want` \| `need` | Enables mutual TLS (mTLS). Requires `ENABLE_TLS=true` (fails closed otherwise unless a custom `FUSEKI_JETTY_CONFIG` is mounted). `need` rejects any client without a trusted client cert. |
| `TLS_CLIENT_CA_PATH` | *(unset)* | Path to PEM CA cert (`:ro`) | Required for `TLS_CLIENT_AUTH=want\|need` (unless using `TLS_TRUSTSTORE_PATH`). |
| `TLS_TRUSTSTORE_PATH` | *(unset)* | Path to `.p12` / `.jks` truststore (`:ro`) | Alternative to `TLS_CLIENT_CA_PATH`; requires `TLS_TRUSTSTORE_PASSWORD_FILE` or `TLS_TRUSTSTORE_PASSWORD`. |
| `TLS_HEALTHCHECK_CERT_PATH` | *(unset)* | Path to PEM client cert (`:ro`) | Used by built-in `HEALTHCHECK` on loopback when `TLS_CLIENT_AUTH=need`. |
| `TLS_HEALTHCHECK_KEY_PATH` | *(unset)* | Path to PEM client key (`:ro`) | Paired with `TLS_HEALTHCHECK_CERT_PATH`. |
| `TLS_SNI_HOST_CHECK` | `false` | `true` \| `false` | Keep `false` when connecting via IP / loopback healthcheck / internal proxy hostname; set `true` for strict public SNI enforcement. |
| `TRUST_PROXY_HEADERS` | `false` | `true` \| `false` | Enables Jetty `ForwardedRequestCustomizer` (`X-Forwarded-Proto/Host/Port/For`). **Only enable when Fuseki is isolated behind a trusted reverse proxy.** |
| `FUSEKI_JETTY_CONFIG` | `/fuseki/config/jetty.xml` | Path to custom Jetty 12 XML | If this file exists, it completely overrides generated `/fuseki/run/jetty.xml` and transfers transport/mTLS configuration ownership to that XML file. |

---

## Step 0: Prepare Credentials & Certificates

1. **Production Shiro credentials** (never use `ALLOW_DEFAULT_CREDENTIALS=true` in production):
   Mount a custom `shiro.ini` at `/fuseki/config/shiro.ini:ro` with unique salted hashes generated via
   `uv run pgfuseki auth hash-password --user <name> --roles <role>` (see [Operations Guide](operations.md#authentication--authorization)).
2. **Permissions for non-root UID `10001`**:
   Mounted TLS files must be readable by container UID/GID `10001:10001` (e.g., `chown 10001:10001` + `chmod 0400`, or
   Kubernetes `secret` with `defaultMode: 0440` and `fsGroup: 10001`).
3. **Where certificates come from in practice**:
   - **Let's Encrypt / cert-manager / Azure Key Vault CSI**: already give you PEM `tls.crt` + `tls.key` — mount them directly with `TLS_CERT_PATH` + `TLS_KEY_PATH` (no `keytool` conversion needed!).
   - **Existing Java PKCS12/JKS keystore**: mount it directly with `TLS_KEYSTORE_PATH` + `TLS_KEYSTORE_PASSWORD_FILE`.
   - **Quick local test PKI (self-signed CA + server cert)**:
     ```bash
     mkdir -p ./tls && cd ./tls
     openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
       -days 365 -subj "/CN=pgfuseki-local-ca" -keyout ca.key -out ca.crt \
       -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign"
     openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
       -subj "/CN=fuseki.internal" -keyout server.key -out server.csr
     openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
       -days 90 -out server.crt \
       -extfile <(printf "subjectAltName=DNS:localhost,DNS:fuseki-dmz,IP:127.0.0.1\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n")
     ```

---

## Mode A: Direct Native TLS (`:8443`)

Use Mode A when clients talk directly to `pgfuseki` over HTTPS without an external reverse proxy. Plaintext port
`3030` is automatically disabled.

### Option A1 — PEM Certificate + Private Key (Let's Encrypt / cert-manager / Vault)

```bash
podman run -d --name pgfuseki \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -e ENABLE_TLS=true \
  -e TLS_CERT_PATH=/fuseki/tls/server.crt \
  -e TLS_KEY_PATH=/fuseki/tls/server.key \
  -v ./config:/fuseki/config:ro \
  -v ./tls:/fuseki/tls:ro \
  -v fuseki-data:/fuseki/data \
  -p 8443:8443 \
  ghcr.io/jtiemer/pgfuseki:0.2.0
```

### Option A2 — PKCS12 / JKS Keystore + Secret Password File

```bash
podman run -d --name pgfuseki \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -e ENABLE_TLS=true \
  -e TLS_KEYSTORE_PATH=/fuseki/tls/server.p12 \
  -e TLS_KEYSTORE_PASSWORD_FILE=/fuseki/tls/server.p12.pass \
  -v ./config:/fuseki/config:ro \
  -v ./tls:/fuseki/tls:ro \
  -v fuseki-data:/fuseki/data \
  -p 8443:8443 \
  ghcr.io/jtiemer/pgfuseki:0.2.0
```

### Verify Mode A & Run Backups Over HTTPS

```bash
# Health check with your CA certificate (plaintext :3030 is closed)
curl --cacert ./tls/ca.crt https://127.0.0.1:8443/$/ping

# Streaming MVCC backup over verified HTTPS
export PGFUSEKI_BACKUP_PASSWORD="your-backup-user-password"
pgfuseki data backup \
  --url https://127.0.0.1:8443 \
  --ca-bundle ./tls/ca.crt \
  --dataset default \
  --target-dir ./backups
```

---

## Mode B: DMZ Reverse Proxy (Caddy HTTPS → `--internal` DMZ HTTP `:3030`)

Use Mode B when an edge proxy (Caddy, NGINX, Kubernetes Ingress, Azure Application Gateway) terminates TLS and sits
in front of a private, non-routable DMZ network where `pgfuseki` has **zero published host ports**.

### 1. `Caddyfile` (Automatic Let's Encrypt or Custom Certs)

```caddyfile
# For public domains with automatic Let's Encrypt, replace the block header with `graph.example.com {`
# and remove the `tls ...` line. For internal PKI, provide your mounted cert + key:
https://graph.internal:443 {
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy http://fuseki-dmz:3030
}
```

Caddy automatically sets `X-Forwarded-Proto: https`, `X-Forwarded-Host`, and `X-Forwarded-For` (stripping forged
client values) and forwards `Authorization` headers verbatim to Fuseki.

### 2. Start Isolated DMZ Network + Fuseki + Caddy

```bash
# Create an external edge network and a strictly --internal DMZ backend network
podman network create fuseki-edge
podman network create --internal fuseki-dmz

# Fuseki attaches ONLY to fuseki-dmz with ZERO published host ports
podman run -d --name fuseki-dmz \
  --network fuseki-dmz \
  --read-only \
  --tmpfs /fuseki/run:mode=1777 \
  --tmpfs /tmp:mode=1777 \
  -e TRUST_PROXY_HEADERS=true \
  -v ./config:/fuseki/config:ro \
  -v fuseki-data:/fuseki/data \
  ghcr.io/jtiemer/pgfuseki:0.2.0

# Caddy publishes HTTPS :443 on the edge network and connects into the internal DMZ
podman run -d --name fuseki-proxy \
  --network fuseki-edge \
  -p 443:443 \
  -v ./Caddyfile:/etc/caddy/Caddyfile:ro \
  -v ./tls:/etc/caddy/certs:ro \
  docker.io/library/caddy:2.11.9-alpine
podman network connect fuseki-dmz fuseki-proxy
```

---

## Mode C: DMZ End-to-End TLS + Mutual TLS (`mTLS`)

Use Mode C in zero-trust or regulated environments where **no unencrypted traffic is permitted inside the DMZ** AND
only an authenticated reverse proxy holding a CA-signed client certificate may connect to Fuseki.

### 1. Issue a Client Certificate for Caddy (Signed by the Same Internal CA)

```bash
openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -subj "/CN=caddy-dmz-proxy" -keyout ./tls/client.key -out ./tls/client.csr
openssl x509 -req -in ./tls/client.csr -CA ./tls/ca.crt -CAkey ./tls/ca.key -CAcreateserial \
  -days 90 -out ./tls/client.crt \
  -extfile <(printf "extendedKeyUsage=clientAuth\nauthorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n")
```

### 2. `Caddyfile` with Upstream TLS Verification + Client Certificate (`mTLS`)

> **Transport pass-through only (Basic / JWT auth):** This `Caddyfile` authenticates Caddy to Fuseki over mTLS and
> forwards client `Authorization` headers (`Basic` or `Bearer <JWT>`). It does **not** authenticate end users or strip
> identity headers—for `AUTH_MODE=proxy-header`, use the identity-asserting gateway recipe in
> [Enterprise Identity Guide — Walkthrough 3](enterprise-identity.md#walkthrough-3-proxy-injected-identity-headers-azure-easyauth--oauth2-proxy--apim).

```caddyfile
https://graph.internal:443 {
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy https://fuseki-dmz:8443 {
        transport http {
            tls_trust_pool file /etc/caddy/certs/ca.crt
            tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
        }
    }
}
```

### 3. Start Fuseki (`TLS_CLIENT_AUTH=need`) + Caddy

```bash
podman network create fuseki-edge
podman network create --internal fuseki-dmz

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
  -e TLS_HEALTHCHECK_CERT_PATH=/fuseki/tls/client.crt \
  -e TLS_HEALTHCHECK_KEY_PATH=/fuseki/tls/client.key \
  -e TRUST_PROXY_HEADERS=true \
  -v ./config:/fuseki/config:ro \
  -v ./tls:/fuseki/tls:ro \
  -v fuseki-data:/fuseki/data \
  ghcr.io/jtiemer/pgfuseki:0.2.0

podman run -d --name fuseki-proxy \
  --network fuseki-edge \
  -p 443:443 \
  -v ./Caddyfile:/etc/caddy/Caddyfile:ro \
  -v ./tls:/etc/caddy/certs:ro \
  docker.io/library/caddy:2.11.9-alpine
podman network connect fuseki-dmz fuseki-proxy
```

Any rogue container inside `fuseki-dmz` attempting to connect to `https://fuseki-dmz:8443` without a CA-signed client
certificate fails the TLS handshake immediately.

---

## Troubleshooting

- **`ERROR: ENABLE_TLS=true requires TLS_KEYSTORE_PATH (+ password) or TLS_CERT_PATH + TLS_KEY_PATH`**: Mount either a
  keystore + password file OR a PEM cert + key (never both at once).
- **Permission denied reading `/fuseki/tls/*` under rootless Podman / Kubernetes**: Ensure mounted files are readable
  by UID/GID `10001:10001`.
- **Container stays `unhealthy` with `TLS_CLIENT_AUTH=need`**: Provide `TLS_HEALTHCHECK_CERT_PATH` and
  `TLS_HEALTHCHECK_KEY_PATH` (or configure an external orchestrator TCP/exec probe).
- **`HTTP 400 Invalid SNI`**: Only occurs if you opted into `TLS_SNI_HOST_CHECK=true` while connecting by IP address or
  a mismatched internal hostname; leave `TLS_SNI_HOST_CHECK=false` (default) for IP/proxy connections.
