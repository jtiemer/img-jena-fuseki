"""Enterprise identity integration tests: OIDC/JWKS Bearer JWT, hybrid jwt+basic, and proxy headers."""

import base64
import contextlib
import json
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import (
    BACKUP_USER_AUTH,
    generate_ephemeral_pki,
    generate_rsa_jwks_and_signer,
    https_request,
    wait_for_https_ping,
)
from perfectly_good_fuseki.common import DEFAULT_HOST, run_cmd
from perfectly_good_fuseki.container import find_free_port

pytestmark = pytest.mark.integration


@pytest.mark.capability("enterprise_jwt_shiro_rbac")
def test_enterprise_jwt_shiro_rbac_and_adversarial_tokens_behind_caddy(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Verify RS256 JWT + JWKS dynamic group-to-role RBAC, hybrid Basic Auth, and adversarial 401/403 behind Caddy."""
    suffix = uuid.uuid4().hex[:8]
    edge_net = f"pgfuseki-it-edgejwt-{suffix}"
    dmz_net = f"pgfuseki-it-dmzjwt-{suffix}"
    fuseki_cname = f"pgfuseki-it-jwt-db-{suffix}"
    caddy_cname = f"pgfuseki-it-jwt-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8490)
    labels = ephemeral_label_args()

    pki = generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    jwks_dir = tmp_path / "jwks"
    sign_jwt = generate_rsa_jwks_and_signer(jwks_dir / "jwks.json")

    issuer = "https://login.microsoftonline.com/test-tenant-id/v2.0"
    audience = "api://pgfuseki-test"

    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy http://{fuseki_cname}:3030
}}
""",
        encoding="utf-8",
    )
    caddyfile.chmod(0o644)

    run_cmd([runtime, "network", "create", *labels, edge_net], capture=True)
    run_cmd([runtime, "network", "create", "--internal", *labels, dmz_net], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                fuseki_cname,
                *labels,
                "--network",
                dmz_net,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "TRUST_PROXY_HEADERS=true",
                "-e",
                "AUTH_MODE=jwt+basic",
                "-e",
                "JWT_JWKS_URL=file:///fuseki/jwks/jwks.json",
                "-e",
                f"JWT_ISSUER={issuer}",
                "-e",
                f"JWT_AUDIENCE={audience}",
                "-e",
                "JWT_GROUPS_CLAIM=roles",
                "-e",
                "AUTH_ROLE_MAP_ADMIN=Fuseki.Admin",
                "-e",
                "AUTH_ROLE_MAP_WRITE=Fuseki.Write",
                "-e",
                "AUTH_ROLE_MAP_READ=Fuseki.Read",
                "-e",
                "AUTH_ROLE_MAP_BACKUP=Fuseki.Backup",
                "-v",
                f"{jwks_dir}:/fuseki/jwks:ro",
                test_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                caddy_cname,
                *labels,
                "--network",
                edge_net,
                "-p",
                f"127.0.0.1:{proxy_port}:8443",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        wait_for_https_ping(proxy_url, pki["ca_crt"])

        now_ts = int(time.time())

        def _bearer(sub: str, roles: list[str], **extra: Any) -> dict[str, str]:
            claims = {
                "sub": sub,
                "iss": extra.pop("iss", issuer),
                "aud": extra.pop("aud", audience),
                "exp": extra.pop("exp", now_ts + 300),
                "nbf": extra.pop("nbf", now_ts - 10),
                "roles": roles,
            }
            return {"Authorization": f"Bearer {sign_jwt(claims, **extra)}"}

        # 1. Legitimate dynamic users (none exist in shiro.ini!).
        assert (
            https_request(
                proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=_bearer("alice", ["Fuseki.Admin"])
            )[0]
            == 200
        )
        assert (
            https_request(
                proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=_bearer("bob", ["Fuseki.Write"])
            )[0]
            == 403
        )
        upd = urllib.parse.urlencode({"update": 'INSERT DATA { <http://ex/jwt> <http://ex/p> "ok" . }'})
        upd_hdr = {"Content-Type": "application/x-www-form-urlencoded"}
        assert https_request(
            proxy_url,
            "POST",
            "/default/update",
            ca_bundle=pki["ca_crt"],
            body=upd,
            headers=upd_hdr | _bearer("bob", ["Fuseki.Write"]),
        )[0] in {200, 204}
        assert (
            https_request(
                proxy_url,
                "POST",
                "/default/update",
                ca_bundle=pki["ca_crt"],
                body=upd,
                headers=upd_hdr | _bearer("carol", ["Fuseki.Read"]),
            )[0]
            == 403
        )
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("carol", ["Fuseki.Read"]),
            )[0]
            == 200
        )
        assert (
            https_request(
                proxy_url, "GET", "/default/get", ca_bundle=pki["ca_crt"], headers=_bearer("svc-bk", ["Fuseki.Backup"])
            )[0]
            == 200
        )
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("svc-bk", ["Fuseki.Backup"]),
            )[0]
            == 403
        )

        # 2. Hybrid mode: local backup_user Basic Auth works on /default/get and is denied on /default/query.
        assert https_request(proxy_url, "GET", "/default/get", ca_bundle=pki["ca_crt"], auth=BACKUP_USER_AUTH)[0] == 200
        assert (
            https_request(
                proxy_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=pki["ca_crt"], auth=BACKUP_USER_AUTH
            )[0]
            == 403
        )

        # 3. Adversarial / illegitimate tokens!
        # Valid user with unmapped group -> 403 Forbidden.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("mallory", ["HR.Interns"]),
            )[0]
            == 403
        )
        # Expired JWT -> 401 Unauthorized.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], exp=now_ts - 600),
            )[0]
            == 401
        )
        # Wrong audience -> 401 Unauthorized.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], aud="https://graph.microsoft.com"),
            )[0]
            == 401
        )
        # Wrong issuer -> 401 Unauthorized.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], iss="https://evil.example"),
            )[0]
            == 401
        )
        # Tampered signature -> 401 Unauthorized.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], tamper_sig=True),
            )[0]
            == 401
        )
        # alg:none downgrade attack -> 401 Unauthorized.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("eve", ["Fuseki.Admin"], alg="none"),
            )[0]
            == 401
        )
        # Anonymous -> 401 Unauthorized.
        assert https_request(proxy_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=pki["ca_crt"])[0] == 401
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)


@pytest.mark.capability("enterprise_proxy_header_auth")
def test_enterprise_proxy_header_auth_mtls_and_forged_header_rejection(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Verify proxy-header auth (X-Forwarded-* & Azure EasyAuth) with mTLS, shared secret, and fail-closed guards."""
    suffix = uuid.uuid4().hex[:8]
    labels = ephemeral_label_args()

    # 1. Fail-closed startup guard: AUTH_MODE=proxy-header without mTLS/secret/explicit VLAN opt-in exits non-zero.
    bad = run_cmd(
        [runtime, "run", "--rm", *labels, "-e", "AUTH_MODE=proxy-header", test_image],
        check=False,
        capture=True,
    )
    assert bad.returncode != 0
    assert "ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true" in (bad.stdout + bad.stderr)

    # 2. Mode C mTLS + shared secret + EasyAuth & X-Forwarded-User/Groups behind Caddy!
    edge_net = f"pgfuseki-it-edgeph-{suffix}"
    dmz_net = f"pgfuseki-it-dmzph-{suffix}"
    fuseki_cname = f"pgfuseki-it-ph-db-{suffix}"
    caddy_cname = f"pgfuseki-it-ph-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8500)

    pki = generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    secret_file = pki["ca_crt"].parent / "proxy.secret"
    secret_file.write_text("dmz-shared-secret-value\n", encoding="utf-8")
    secret_file.chmod(0o644)

    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    reverse_proxy https://{fuseki_cname}:8443 {{
        transport http {{
            tls_trust_pool file /etc/caddy/certs/ca.crt
            tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    caddyfile.chmod(0o644)

    run_cmd([runtime, "network", "create", *labels, edge_net], capture=True)
    run_cmd([runtime, "network", "create", "--internal", *labels, dmz_net], capture=True)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                fuseki_cname,
                *labels,
                "--network",
                dmz_net,
                "--read-only",
                "--tmpfs",
                "/fuseki/run:mode=1777",
                "--tmpfs",
                "/tmp:mode=1777",
                "-e",
                "ENABLE_TLS=true",
                "-e",
                "TLS_CERT_PATH=/fuseki/tls/server.crt",
                "-e",
                "TLS_KEY_PATH=/fuseki/tls/server.key",
                "-e",
                "TLS_CLIENT_AUTH=need",
                "-e",
                "TLS_CLIENT_CA_PATH=/fuseki/tls/ca.crt",
                "-e",
                "TRUST_PROXY_HEADERS=true",
                "-e",
                "AUTH_MODE=proxy-header",
                "-e",
                "PROXY_AUTH_SHARED_SECRET_FILE=/fuseki/tls/proxy.secret",
                "-e",
                "AUTH_ROLE_MAP_ADMIN=Fuseki.Admin",
                "-e",
                "AUTH_ROLE_MAP_READ=Fuseki.Read",
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                test_image,
            ],
            capture=True,
        )
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                caddy_cname,
                *labels,
                "--network",
                edge_net,
                "-p",
                f"127.0.0.1:{proxy_port}:8443",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        wait_for_https_ping(proxy_url, pki["ca_crt"])

        # Forged identity headers WITHOUT valid shared secret -> 401 Unauthorized!
        forged_hdr = {"X-Forwarded-User": "attacker", "X-Forwarded-Groups": "Fuseki.Admin"}
        assert https_request(proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=forged_hdr)[0] == 401

        # Valid mTLS + shared secret + X-Forwarded-User/Groups -> dynamic RBAC enforced!
        sec_hdr = {"X-Proxy-Auth-Secret": "dmz-shared-secret-value"}
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-Forwarded-User": "carol", "X-Forwarded-Groups": "Fuseki.Read"},
            )[0]
            == 200
        )
        assert (
            https_request(
                proxy_url,
                "GET",
                "/$/server",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-Forwarded-User": "carol", "X-Forwarded-Groups": "Fuseki.Read"},
            )[0]
            == 403
        )
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-Forwarded-User": "mallory", "X-Forwarded-Groups": "Unmapped"},
            )[0]
            == 403
        )

        # Azure App Service / Container Apps EasyAuth X-MS-CLIENT-PRINCIPAL base64 JSON!
        easy_auth_payload = base64.b64encode(
            json.dumps(
                {
                    "auth_typ": "aad",
                    "userDetails": "alice@corp.example",
                    "claims": [{"typ": "roles", "val": "Fuseki.Admin"}],
                }
            ).encode("utf-8")
        ).decode("ascii")
        assert (
            https_request(
                proxy_url,
                "GET",
                "/$/server",
                ca_bundle=pki["ca_crt"],
                headers=sec_hdr | {"X-MS-CLIENT-PRINCIPAL": easy_auth_payload},
            )[0]
            == 200
        )
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)
