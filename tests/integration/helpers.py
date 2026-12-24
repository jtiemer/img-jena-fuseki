"""Shared constants and helpers for container integration test modules."""

import base64
import ipaddress
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from perfectly_good_fuseki.backup import (
    BackupConfig,
    FilesystemTargetConfig,
    FusekiSourceConfig,
    SecretRef,
    run_backup,
    verify_backup,
)
from perfectly_good_fuseki.common import find_repo_root
from perfectly_good_fuseki.http_client import FusekiResponse, http_request

if TYPE_CHECKING:
    from conftest import FusekiInstance

ROOT_DIR = find_repo_root()
ADMIN_AUTH = ("admin", "change-me")
RW_USER_AUTH = ("rw_user", "change-me")
RO_USER_AUTH = ("ro_user", "change-me")
BACKUP_USER_AUTH = ("backup_user", "change-me")
MOTO_TEST_CREDS = ("testing", "testing")


def sparql_query(
    inst: FusekiInstance,
    sparql: str,
    *,
    auth: tuple[str, str] | None = ADMIN_AUTH,
    accept: str = "application/sparql-results+json",
) -> FusekiResponse:
    qs = urllib.parse.urlencode({"query": sparql})
    resp = http_request(
        inst.host,
        inst.port,
        "GET",
        f"/default/query?{qs}",
        headers={"Accept": accept},
        auth=auth,
    )
    assert resp is not None, "failed to reach Fuseki /default/query"
    return resp


def sparql_update(
    inst: FusekiInstance,
    update: str,
    *,
    auth: tuple[str, str] | None = ADMIN_AUTH,
) -> FusekiResponse:
    body = urllib.parse.urlencode({"update": update})
    resp = http_request(
        inst.host,
        inst.port,
        "POST",
        "/default/update",
        body=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        auth=auth,
    )
    assert resp is not None, "failed to reach Fuseki /default/update"
    return resp


def generate_ephemeral_pki(base_dir: Path, *, server_dns_names: tuple[str, ...]) -> dict[str, Path]:
    """Generate an ephemeral Root CA, server cert (PEM + PKCS12), proxy cert, and mTLS client cert."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    base_dir.mkdir(parents=True, exist_ok=True)
    base_dir.chmod(0o755)
    now = datetime.now(UTC)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pgfuseki-it-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    def _issue_leaf(cn: str, *, dns_names: tuple[str, ...], client_auth: bool = False) -> tuple[Any, Any]:
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .issuer_name(ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        )
        san_entries: list[x509.GeneralName] = [
            x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
            *[x509.DNSName(name) for name in dns_names],
        ]
        builder = builder.add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        builder = builder.add_extension(
            x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False
        )
        ekus = [ExtendedKeyUsageOID.CLIENT_AUTH] if client_auth else [ExtendedKeyUsageOID.SERVER_AUTH]
        builder = builder.add_extension(x509.ExtendedKeyUsage(ekus), critical=False)
        return leaf_key, builder.sign(ca_key, hashes.SHA256())

    srv_key, srv_cert = _issue_leaf("pgfuseki-server", dns_names=("localhost", *server_dns_names))
    proxy_key, proxy_cert = _issue_leaf("caddy-edge", dns_names=("localhost",))
    cli_key, cli_cert = _issue_leaf("caddy-mtls-client", dns_names=("caddy",), client_auth=True)

    def _write_readable(path: Path, data: bytes) -> Path:
        path.write_bytes(data)
        path.chmod(0o644)
        return path

    ca_crt_path = _write_readable(base_dir / "ca.crt", ca_cert.public_bytes(serialization.Encoding.PEM))
    srv_crt_path = _write_readable(base_dir / "server.crt", srv_cert.public_bytes(serialization.Encoding.PEM))
    srv_key_path = _write_readable(
        base_dir / "server.key",
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    ks_password = "it-p12-pass&<1>"
    p12_bytes = pkcs12.serialize_key_and_certificates(
        name=b"fuseki",
        key=srv_key,
        cert=srv_cert,
        cas=[ca_cert],
        encryption_algorithm=serialization.BestAvailableEncryption(ks_password.encode("utf-8")),
    )
    p12_path = _write_readable(base_dir / "server.p12", p12_bytes)
    p12_pass_path = _write_readable(base_dir / "server.p12.pass", f"{ks_password}\n".encode())

    proxy_crt_path = _write_readable(base_dir / "proxy.crt", proxy_cert.public_bytes(serialization.Encoding.PEM))
    proxy_key_path = _write_readable(
        base_dir / "proxy.key",
        proxy_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    cli_crt_path = _write_readable(base_dir / "client.crt", cli_cert.public_bytes(serialization.Encoding.PEM))
    cli_key_path = _write_readable(
        base_dir / "client.key",
        cli_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )

    return {
        "ca_crt": ca_crt_path,
        "srv_crt": srv_crt_path,
        "srv_key": srv_key_path,
        "p12": p12_path,
        "p12_pass": p12_pass_path,
        "proxy_crt": proxy_crt_path,
        "proxy_key": proxy_key_path,
        "cli_crt": cli_crt_path,
        "cli_key": cli_key_path,
    }


def https_request(
    base_url: str,
    method: str,
    path: str,
    *,
    ca_bundle: Path,
    auth: tuple[str, str] | None = None,
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str]:
    req_headers = dict(headers or {})
    if auth is not None:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode("ascii")
        req_headers["Authorization"] = f"Basic {token}"
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(  # noqa: S310
        f"{base_url.rstrip('/')}{path}", data=data, headers=req_headers, method=method
    )
    ctx = ssl.create_default_context(cafile=str(ca_bundle))
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def wait_for_https_ping(base_url: str, ca_bundle: Path, *, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    last_err = "no response"
    while time.monotonic() < deadline:
        try:
            status, _ = https_request(base_url, "GET", "/$/ping", ca_bundle=ca_bundle, timeout=3.0)
            if status == 200:
                return
            last_err = f"HTTP {status}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.4)
    pytest.fail(f"HTTPS endpoint {base_url}/$/ping did not become healthy within {timeout}s ({last_err})")


def verify_https_api_rbac_and_backup_surface(
    base_url: str,
    ca_bundle: Path,
    backup_dir: Path,
    *,
    marker_term: str,
) -> None:
    """Exercise full interactive Fuseki API + Shiro RBAC + streaming HTTPS backup over a TLS/proxy topology."""
    # 1. Unauthenticated /$/ping succeeds; protected endpoints reject anonymous with 401.
    st_ping, _ = https_request(base_url, "GET", "/$/ping", ca_bundle=ca_bundle)
    assert st_ping == 200
    st_anon, _ = https_request(base_url, "GET", "/default/query?query=ASK%20%7B%7D", ca_bundle=ca_bundle)
    assert st_anon == 401

    # 2. Verify real CA verification: connecting WITHOUT ca_bundle must fail TLS verification!
    with pytest.raises((urllib.error.URLError, ssl.SSLError)):
        urllib.request.urlopen(f"{base_url}/$/ping", timeout=5.0)  # noqa: S310

    # 3. Shiro RBAC: ro_user & backup_user denied on /update (403); rw_user allowed (200/204).
    update_sparql = (
        "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
        f'INSERT DATA {{ <http://example.org/tls/{marker_term}> rdfs:label "{marker_term} secure graph term" . }}'
    )
    upd_body = urllib.parse.urlencode({"update": update_sparql})
    upd_hdr = {"Content-Type": "application/x-www-form-urlencoded"}
    st_ro = https_request(
        base_url, "POST", "/default/update", ca_bundle=ca_bundle, auth=RO_USER_AUTH, body=upd_body, headers=upd_hdr
    )[0]
    st_bk = https_request(
        base_url, "POST", "/default/update", ca_bundle=ca_bundle, auth=BACKUP_USER_AUTH, body=upd_body, headers=upd_hdr
    )[0]
    st_rw = https_request(
        base_url, "POST", "/default/update", ca_bundle=ca_bundle, auth=RW_USER_AUTH, body=upd_body, headers=upd_hdr
    )[0]
    assert st_ro == 403
    assert st_bk == 403
    assert st_rw in {200, 204}

    # 4. SPARQL Query + Lucene fulltext search works through TLS/proxy (ro_user allowed, backup_user denied).
    q_lucene = urllib.parse.urlencode(
        {"query": f'PREFIX text: <http://jena.apache.org/text#> SELECT ?s WHERE {{ ?s text:query "{marker_term}" }}'}
    )
    st_bk_q, _ = https_request(
        base_url, "GET", f"/default/query?{q_lucene}", ca_bundle=ca_bundle, auth=BACKUP_USER_AUTH
    )
    assert st_bk_q == 403
    st_q, body_q = https_request(
        base_url,
        "GET",
        f"/default/query?{q_lucene}",
        ca_bundle=ca_bundle,
        auth=RO_USER_AUTH,
        headers={"Accept": "application/sparql-results+json"},
    )
    assert st_q == 200
    assert [r["s"]["value"] for r in json.loads(body_q)["results"]["bindings"]] == [
        f"http://example.org/tls/{marker_term}"
    ]

    # 5. GSP read + SHACL validation over TLS/proxy.
    st_gsp, body_gsp = https_request(
        base_url,
        "GET",
        "/default/get",
        ca_bundle=ca_bundle,
        auth=BACKUP_USER_AUTH,
        headers={"Accept": "application/n-quads"},
    )
    assert st_gsp == 200 and f"http://example.org/tls/{marker_term}" in body_gsp

    shacl_shape = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "[] a sh:NodeShape ; sh:targetSubjectsOf rdfs:label ; sh:property [ sh:path rdfs:label ; sh:minCount 1 ] .\n"
    )
    st_shacl, body_shacl = https_request(
        base_url,
        "POST",
        "/default/shacl?graph=default",
        ca_bundle=ca_bundle,
        auth=RO_USER_AUTH,
        body=shacl_shape,
        headers={"Content-Type": "text/turtle", "Accept": "text/turtle"},
    )
    assert st_shacl == 200 and "sh:conforms" in body_shacl

    # 6. Admin endpoint enforces admin role.
    assert https_request(base_url, "GET", "/$/server", ca_bundle=ca_bundle, auth=RW_USER_AUTH)[0] == 403
    assert https_request(base_url, "GET", "/$/server", ca_bundle=ca_bundle, auth=ADMIN_AUTH)[0] == 200

    # 7. Streaming HTTPS backup using dedicated backup_user + CA bundle verification.
    cfg = BackupConfig(
        source=FusekiSourceConfig(
            mode="http-stream",
            url=base_url,
            datasets=("default",),
            username=BACKUP_USER_AUTH[0],
            password=SecretRef("direct", BACKUP_USER_AUTH[1]),
            verify_tls=True,
            ca_bundle=ca_bundle,
        ),
        target=FilesystemTargetConfig(path=backup_dir, prefix=marker_term),
    )
    results = run_backup(cfg)
    assert len(results) == 1 and results[0].manifest.quad_count >= 1
    assert verify_backup(cfg, manifest_key=results[0].manifest_key).stats.plaintext_bytes > 0


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def generate_rsa_jwks_and_signer(jwks_path: Path, *, kid: str = "entra-key-1"):
    """Generate an ephemeral RSA-2048 keypair, write JWKS JSON, and return an RS256 JWT signer."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()

    def _int_b64(val: int) -> str:
        length = (val.bit_length() + 7) // 8
        return b64url(val.to_bytes(length, "big"))

    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _int_b64(pub_nums.n),
                "e": _int_b64(pub_nums.e),
            }
        ]
    }
    jwks_path.parent.mkdir(parents=True, exist_ok=True)
    jwks_path.parent.chmod(0o755)
    jwks_path.write_text(json.dumps(jwks), encoding="utf-8")
    jwks_path.chmod(0o644)

    def _sign(claims: dict[str, Any], *, alg: str = "RS256", tamper_sig: bool = False) -> str:
        hdr = b64url(json.dumps({"alg": alg, "typ": "JWT", "kid": kid}).encode("utf-8"))
        body = b64url(json.dumps(claims).encode("utf-8"))
        signing_input = f"{hdr}.{body}".encode("ascii")
        if alg == "none":
            return f"{hdr}.{body}."
        sig = bytearray(priv.sign(signing_input, padding.PKCS1v15(), hashes.SHA256()))
        if tamper_sig:
            sig[0] ^= 0xFF
        return f"{hdr}.{body}.{b64url(bytes(sig))}"

    return _sign
