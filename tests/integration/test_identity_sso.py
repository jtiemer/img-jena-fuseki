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
    ADMIN_AUTH,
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

        # 2. Hybrid mode: local Basic Auth works AND external "admin" subject MUST NOT inherit local roles (#167).
        assert https_request(proxy_url, "GET", "/default/get", ca_bundle=pki["ca_crt"], auth=BACKUP_USER_AUTH)[0] == 200
        assert (
            https_request(
                proxy_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=pki["ca_crt"], auth=BACKUP_USER_AUTH
            )[0]
            == 403
        )
        assert https_request(proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], auth=ADMIN_AUTH)[0] == 200
        # External JWT subject="admin" with zero mapped roles -> 403 (must NOT inherit local shiro.ini admin!).
        assert (
            https_request(proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=_bearer("admin", []))[0]
            == 403
        )
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("admin", []),
            )[0]
            == 403
        )
        # External JWT subject="admin" with only Fuseki.Read -> allowed query, denied /$/server and /update.
        assert (
            https_request(
                proxy_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                headers=_bearer("admin", ["Fuseki.Read"]),
            )[0]
            == 200
        )
        assert (
            https_request(
                proxy_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=_bearer("admin", ["Fuseki.Read"])
            )[0]
            == 403
        )
        assert (
            https_request(
                proxy_url,
                "POST",
                "/default/update",
                ca_bundle=pki["ca_crt"],
                body=upd,
                headers=upd_hdr | _bearer("admin", ["Fuseki.Read"]),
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
    """Verify edge-authenticating Caddy gateway, header stripping, hybrid isolation, EasyAuth claims, and guards."""
    suffix = uuid.uuid4().hex[:8]
    labels = ephemeral_label_args()

    # 1. Fail-closed startup guards: missing trust mechanism and empty shared-secret file exit non-zero.
    bad = run_cmd(
        [runtime, "run", "--rm", *labels, "-e", "AUTH_MODE=proxy-header", test_image],
        check=False,
        capture=True,
    )
    assert bad.returncode != 0
    assert "ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true" in (bad.stdout + bad.stderr)

    empty_secret_dir = tmp_path / "empty-secret"
    empty_secret_dir.mkdir(mode=0o755)
    empty_secret_file = empty_secret_dir / "proxy.secret"
    empty_secret_file.write_text("   \n", encoding="utf-8")
    empty_secret_file.chmod(0o644)
    bad_empty = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *labels,
            "-e",
            "AUTH_MODE=proxy-header",
            "-e",
            "PROXY_AUTH_SHARED_SECRET_FILE=/fuseki/sec/proxy.secret",
            "-v",
            f"{empty_secret_dir}:/fuseki/sec:ro",
            test_image,
        ],
        check=False,
        capture=True,
    )
    assert bad_empty.returncode != 0
    assert "PROXY_AUTH_SHARED_SECRET_FILE is empty" in (bad_empty.stdout + bad_empty.stderr)

    # 2. Identity-asserting Caddy gateway (mTLS + shared secret) in front of proxy-header+basic Fuseki.
    # The test client NEVER possesses the proxy shared secret or client certificate.
    edge_net = f"pgfuseki-it-edgeph-{suffix}"
    dmz_net = f"pgfuseki-it-dmzph-{suffix}"
    fuseki_cname = f"pgfuseki-it-ph-db-{suffix}"
    caddy_cname = f"pgfuseki-it-ph-caddy-{suffix}"
    gw_port = find_free_port(DEFAULT_HOST, 8500)
    easyauth_port = find_free_port(DEFAULT_HOST, gw_port + 1)
    passthrough_port = find_free_port(DEFAULT_HOST, easyauth_port + 1)

    pki = generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
    secret_file = pki["ca_crt"].parent / "proxy.secret"
    secret_file.write_text("dmz-shared-secret-value\n", encoding="utf-8")
    secret_file.chmod(0o644)

    # Generate bcrypt hash via the pinned Caddy image for edge basic_auth.
    edge_pass = "edge-gateway-pass"
    edge_hash = run_cmd(
        [runtime, "run", "--rm", *labels, caddy_image, "caddy", "hash-password", "--plaintext", edge_pass],
        capture=True,
    ).stdout.strip()

    # Real Azure App Service / Container Apps claims-only X-MS-CLIENT-PRINCIPAL (NO top-level userDetails!).
    easy_auth_payload = base64.b64encode(
        json.dumps(
            {
                "auth_typ": "aad",
                "name_typ": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
                "role_typ": "http://schemas.microsoft.com/ws/2008/06/identity/claims/role",
                "claims": [
                    {
                        "typ": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
                        "val": "alice@corp.example",
                    },
                    {
                        "typ": "http://schemas.microsoft.com/ws/2008/06/identity/claims/role",
                        "val": "Fuseki.Admin",
                    },
                ],
            }
        ).encode("utf-8")
    ).decode("ascii")

    # Three distinct Caddy listeners:
    # - :8443: edge-authenticating gateway (strips incoming identity/secret headers, injects verified X-Forwarded-*)
    # - :8444: edge-authenticating EasyAuth gateway (strips incoming headers, injects claims-only X-MS-CLIENT-PRINCIPAL)
    # - :8445: mTLS pass-through WITHOUT shared secret (proves missing secret is rejected AND local Basic Auth works)
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        f"""{{
    auto_https off
    admin off
}}
https://:8443 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    handle /$/ping {{
        reverse_proxy https://{fuseki_cname}:8443 {{
            transport http {{
                tls_trust_pool file /etc/caddy/certs/ca.crt
                tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
            }}
        }}
    }}
    handle {{
        route {{
            basic_auth {{
                alice {edge_hash}
                carol {edge_hash}
                mallory {edge_hash}
                admin {edge_hash}
            }}
            map {{http.auth.user.id}} {{edge_groups}} {{
                alice   Fuseki.Admin
                carol   Fuseki.Read
                mallory Unmapped
                admin   Unmapped
            }}
            reverse_proxy https://{fuseki_cname}:8443 {{
                header_up -Authorization
                header_up -X-MS-CLIENT-PRINCIPAL
                header_up X-Proxy-Auth-Secret "dmz-shared-secret-value"
                header_up X-Forwarded-User {{http.auth.user.id}}
                header_up X-Forwarded-Groups {{edge_groups}}
                transport http {{
                    tls_trust_pool file /etc/caddy/certs/ca.crt
                    tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
                }}
            }}
        }}
    }}
}}
https://:8444 {{
    tls /etc/caddy/certs/proxy.crt /etc/caddy/certs/proxy.key
    basic_auth {{
        alice {edge_hash}
    }}
    reverse_proxy https://{fuseki_cname}:8443 {{
        header_up -Authorization
        header_up -X-Forwarded-User
        header_up -X-Forwarded-Groups
        header_up X-Proxy-Auth-Secret "dmz-shared-secret-value"
        header_up X-MS-CLIENT-PRINCIPAL "{easy_auth_payload}"
        transport http {{
            tls_trust_pool file /etc/caddy/certs/ca.crt
            tls_client_auth /etc/caddy/certs/client.crt /etc/caddy/certs/client.key
        }}
    }}
}}
https://:8445 {{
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
                "ALLOW_DEFAULT_CREDENTIALS=true",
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
                "AUTH_MODE=proxy-header+basic",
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
                f"127.0.0.1:{gw_port}:8443",
                "-p",
                f"127.0.0.1:{easyauth_port}:8444",
                "-p",
                f"127.0.0.1:{passthrough_port}:8445",
                "-v",
                f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                "-v",
                f"{pki['ca_crt'].parent}:/etc/caddy/certs:ro",
                caddy_image,
            ],
            capture=True,
        )
        run_cmd([runtime, "network", "connect", dmz_net, caddy_cname], capture=True)

        gw_url = f"https://127.0.0.1:{gw_port}"
        easyauth_url = f"https://127.0.0.1:{easyauth_port}"
        passthrough_url = f"https://127.0.0.1:{passthrough_port}"
        wait_for_https_ping(gw_url, pki["ca_crt"])

        # A. Unauthenticated edge caller forging X-Forwarded-* AND X-MS-CLIENT-PRINCIPAL -> 401!
        forged_all = {
            "X-Forwarded-User": "admin",
            "X-Forwarded-Groups": "Fuseki.Admin",
            "X-MS-CLIENT-PRINCIPAL": easy_auth_payload,
        }
        assert https_request(gw_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=forged_all)[0] == 401

        # B. Authenticated low-privilege caller (carol -> Fuseki.Read) forging admin headers -> stripped by Caddy!
        assert (
            https_request(
                gw_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                auth=("carol", edge_pass),
                headers=forged_all,
            )[0]
            == 200
        )
        assert (
            https_request(
                gw_url,
                "GET",
                "/$/server",
                ca_bundle=pki["ca_crt"],
                auth=("carol", edge_pass),
                headers=forged_all,
            )[0]
            == 403
        )

        # C. Authenticated unmapped caller (mallory) forging admin headers -> 403!
        assert (
            https_request(
                gw_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                auth=("mallory", edge_pass),
                headers=forged_all,
            )[0]
            == 403
        )

        # D. Hybrid collision (#167): external proxy subject "admin" with unmapped groups MUST NOT inherit local admin!
        assert (
            https_request(
                gw_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], auth=("admin", edge_pass), headers=forged_all
            )[0]
            == 403
        )
        assert (
            https_request(
                gw_url,
                "GET",
                "/default/query?query=ASK%20%7B%7D",
                ca_bundle=pki["ca_crt"],
                auth=("admin", edge_pass),
            )[0]
            == 403
        )

        # E. Legitimate gateway admin (alice -> Fuseki.Admin) -> 200!
        assert https_request(gw_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], auth=("alice", edge_pass))[0] == 200

        # F. Real Azure App Service claims-only EasyAuth (NO userDetails) injected by gateway -> 200!
        assert https_request(easyauth_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=forged_all)[0] == 401
        assert (
            https_request(easyauth_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], auth=("alice", edge_pass))[0]
            == 200
        )

        # G. Pass-through without shared secret: forged headers rejected (401), genuine local Basic Auth admin works!
        assert https_request(passthrough_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], headers=forged_all)[0] == 401
        assert https_request(passthrough_url, "GET", "/$/server", ca_bundle=pki["ca_crt"], auth=ADMIN_AUTH)[0] == 200
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)
