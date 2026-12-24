"""Transport security integration tests: Mode A (Native TLS), Mode B (DMZ HTTP), Mode C (DMZ mTLS)."""

import contextlib
import json
import uuid
from pathlib import Path

import pytest

from ephemeral import ephemeral_label_args, teardown_ephemeral
from integration.helpers import (
    generate_ephemeral_pki,
    verify_https_api_rbac_and_backup_surface,
    wait_for_https_ping,
)
from perfectly_good_fuseki.common import DEFAULT_HOST, run_cmd
from perfectly_good_fuseki.container import find_free_port
from perfectly_good_fuseki.http_client import http_request

pytestmark = pytest.mark.integration


@pytest.mark.capability("tls_native_https")
def test_mode_a_native_tls_pkcs12_pem_healthcheck_and_guards(runtime: str, test_image: str, tmp_path: Path) -> None:
    """Mode A: Direct native Jetty HTTPS (:8443) with PKCS12 + PEM certs, closed :3030, and fail-closed guards."""
    pki = generate_ephemeral_pki(tmp_path / "pki", server_dns_names=("pgfuseki",))
    labels = ephemeral_label_args()
    suffix = uuid.uuid4().hex[:8]

    # 1. Fail-closed startup guard: ENABLE_TLS=true without cert/keystore exits non-zero cleanly.
    bad_run = run_cmd(
        [
            runtime,
            "run",
            "--rm",
            *labels,
            "-e",
            "ALLOW_DEFAULT_CREDENTIALS=true",
            "-e",
            "ENABLE_TLS=true",
            test_image,
        ],
        check=False,
        capture=True,
    )
    assert bad_run.returncode != 0
    assert "ENABLE_TLS=true requires" in (bad_run.stdout + bad_run.stderr)

    # 1b. Fail-closed startup guard (#171): TLS_CLIENT_AUTH=need|want without ENABLE_TLS=true exits non-zero.
    for mode in ("need", "want"):
        bad_mtls = run_cmd(
            [
                runtime,
                "run",
                "--rm",
                *labels,
                "-e",
                "ALLOW_DEFAULT_CREDENTIALS=true",
                "-e",
                "ENABLE_TLS=false",
                "-e",
                f"TLS_CLIENT_AUTH={mode}",
                test_image,
            ],
            check=False,
            capture=True,
        )
        assert bad_mtls.returncode != 0
        assert "requires ENABLE_TLS=true" in (bad_mtls.stdout + bad_mtls.stderr)

    # 2. Native HTTPS using PKCS12 keystore + password file (with XML special chars &<1>!).
    cname_p12 = f"pgfuseki-it-tls-p12-{suffix}"
    https_port = find_free_port(DEFAULT_HOST, 8450)
    http_port = find_free_port(DEFAULT_HOST, 3150)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname_p12,
                *labels,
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
                "TLS_KEYSTORE_PATH=/fuseki/tls/server.p12",
                "-e",
                "TLS_KEYSTORE_PASSWORD_FILE=/fuseki/tls/server.p12.pass",
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                "-p",
                f"127.0.0.1:{https_port}:8443",
                "-p",
                f"127.0.0.1:{http_port}:3030",
                test_image,
            ],
            capture=True,
        )
        base_url = f"https://127.0.0.1:{https_port}"
        wait_for_https_ping(base_url, pki["ca_crt"])

        # Plaintext :3030 must be closed (no accidental cleartext fallback when ENABLE_TLS=true).
        assert http_request(DEFAULT_HOST, http_port, "GET", "/$/ping", timeout=2.0) is None

        # TLS HEALTHCHECK command inside the container must succeed!
        hc = run_cmd(
            [
                runtime,
                "exec",
                cname_p12,
                "sh",
                "-c",
                'curl -fsSk "https://127.0.0.1:${TLS_PORT:-8443}/$/ping"',
            ],
            capture=True,
        )
        assert hc.returncode == 0

        verify_https_api_rbac_and_backup_surface(base_url, pki["ca_crt"], tmp_path / "bk-p12", marker_term="modeap12")
    finally:
        teardown_ephemeral(runtime, container=cname_p12)

    # 3. Native HTTPS using PEM cert + key (ephemeral PKCS12 assembled on /fuseki/run tmpfs under --read-only!).
    cname_pem = f"pgfuseki-it-tls-pem-{suffix}"
    pem_port = find_free_port(DEFAULT_HOST, 8460)
    try:
        run_cmd(
            [
                runtime,
                "run",
                "-d",
                "--name",
                cname_pem,
                *labels,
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
                "-v",
                f"{pki['ca_crt'].parent}:/fuseki/tls:ro",
                "-p",
                f"127.0.0.1:{pem_port}:8443",
                test_image,
            ],
            capture=True,
        )
        pem_url = f"https://127.0.0.1:{pem_port}"
        wait_for_https_ping(pem_url, pki["ca_crt"])
        verify_https_api_rbac_and_backup_surface(pem_url, pki["ca_crt"], tmp_path / "bk-pem", marker_term="modeapem")
    finally:
        teardown_ephemeral(runtime, container=cname_pem)


@pytest.mark.capability("dmz_proxy_https_to_http")
def test_mode_b_dmz_caddy_https_to_http_full_surface(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Mode B: Caddy HTTPS edge proxy -> --internal DMZ Fuseki HTTP (:3030) with TRUST_PROXY_HEADERS=true."""
    suffix = uuid.uuid4().hex[:8]
    edge_net = f"pgfuseki-it-edgeb-{suffix}"
    dmz_net = f"pgfuseki-it-dmzb-{suffix}"
    fuseki_cname = f"pgfuseki-it-dmzb-db-{suffix}"
    caddy_cname = f"pgfuseki-it-dmzb-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8470)
    labels = ephemeral_label_args()

    pki = generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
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

        inspected = json.loads(run_cmd([runtime, "inspect", fuseki_cname], capture=True).stdout)[0]
        assert all(v is None for v in (inspected.get("NetworkSettings", {}).get("Ports") or {}).values())

        proxy_url = f"https://127.0.0.1:{proxy_port}"
        wait_for_https_ping(proxy_url, pki["ca_crt"])
        verify_https_api_rbac_and_backup_surface(
            proxy_url, pki["ca_crt"], tmp_path / "bk-modeb", marker_term="modebdmz"
        )
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)


@pytest.mark.capability("dmz_proxy_end_to_end_mtls")
def test_mode_c_dmz_caddy_end_to_end_mtls_full_surface(
    runtime: str, test_image: str, caddy_image: str, tmp_path: Path
) -> None:
    """Mode C: Caddy HTTPS edge -> --internal DMZ Fuseki HTTPS/mTLS (:8443, TLS_CLIENT_AUTH=need) + rogue rejection."""
    suffix = uuid.uuid4().hex[:8]
    edge_net = f"pgfuseki-it-edgec-{suffix}"
    dmz_net = f"pgfuseki-it-dmzc-{suffix}"
    fuseki_cname = f"pgfuseki-it-dmzc-db-{suffix}"
    caddy_cname = f"pgfuseki-it-dmzc-caddy-{suffix}"
    proxy_port = find_free_port(DEFAULT_HOST, 8480)
    labels = ephemeral_label_args()

    pki = generate_ephemeral_pki(tmp_path / "pki", server_dns_names=(fuseki_cname,))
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
                "TLS_HEALTHCHECK_CERT_PATH=/fuseki/tls/client.crt",
                "-e",
                "TLS_HEALTHCHECK_KEY_PATH=/fuseki/tls/client.key",
                "-e",
                "TRUST_PROXY_HEADERS=true",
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

        # 1. Rogue DMZ client WITHOUT a client certificate must be rejected by Jetty mTLS!
        rogue = run_cmd(
            [
                runtime,
                "exec",
                fuseki_cname,
                "curl",
                "-fsSk",
                "--max-time",
                "5",
                "https://127.0.0.1:8443/$/ping",
            ],
            check=False,
            capture=True,
        )
        assert rogue.returncode != 0, "mTLS NeedClientAuth must reject clients without a valid client certificate"

        # 2. Loopback mTLS HEALTHCHECK WITH client cert succeeds!
        mtls_hc = run_cmd(
            [
                runtime,
                "exec",
                fuseki_cname,
                "curl",
                "-fsSk",
                "--cert",
                "/fuseki/tls/client.crt",
                "--key",
                "/fuseki/tls/client.key",
                "https://127.0.0.1:8443/$/ping",
            ],
            capture=True,
        )
        assert mtls_hc.returncode == 0

        # 3. Full SPARQL/Lucene/GSP/SHACL/RBAC + streaming HTTPS backup through Caddy mTLS!
        verify_https_api_rbac_and_backup_surface(
            proxy_url, pki["ca_crt"], tmp_path / "bk-modec", marker_term="modecmtls"
        )
    finally:
        teardown_ephemeral(runtime, container=caddy_cname)
        teardown_ephemeral(runtime, container=fuseki_cname)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", dmz_net], check=False, capture=True)
        with contextlib.suppress(Exception):
            run_cmd([runtime, "network", "rm", edge_net], check=False, capture=True)
