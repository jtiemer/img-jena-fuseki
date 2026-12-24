"""Fast offline POSIX sh unit tests for modularized entrypoint.sh helpers (#189)."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
LIB_DIR = ROOT_DIR / "lib"


def _run_sh(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["sh", "-eu", "-c", script],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )


# ── lib/dataset.sh ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad_name", ["", "../escape", "-leading", "bad name", "a/b", 'x"y'])
def test_dataset_helper_rejects_invalid_dataset_names(bad_name: str) -> None:
    res = _run_sh(
        f'. "{LIB_DIR / "dataset.sh"}"; validate_dataset_name',
        env={"DATASET_NAME": bad_name},
    )
    assert res.returncode != 0
    assert "Invalid DATASET_NAME" in res.stderr


def test_dataset_helper_expands_template_rewrites_default_and_enforces_lucene(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    run_dir = tmp_path / "run"
    cfg_dir.mkdir()
    run_dir.mkdir()

    # 1. Explicit ${DATASET_NAME} template expansion.
    tpl = cfg_dir / "config.ttl"
    tpl.write_text(
        'fuseki:name "${DATASET_NAME}" ;\ntdb2:location "/fuseki/data/${DATASET_NAME}" ;\ntext:TextDataset .\n',
        encoding="utf-8",
    )
    res = _run_sh(
        f'. "{LIB_DIR / "dataset.sh"}"; validate_dataset_name; prepare_dataset_config; printf "%s" "$EFFECTIVE_CONFIG"',
        env={
            "DATASET_NAME": "knowledge_graph",
            "FUSEKI_CONFIG_DIR": str(cfg_dir),
            "FUSEKI_RUN": str(run_dir),
            "REQUIRE_LUCENE": "true",
        },
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == str(run_dir / "config.ttl")
    rendered = (run_dir / "config.ttl").read_text(encoding="utf-8")
    assert 'fuseki:name "knowledge_graph"' in rendered
    assert '"/fuseki/data/knowledge_graph"' in rendered

    # 2. Shipped config.ttl default rewrite.
    shutil.copy(ROOT_DIR / "config" / "config.ttl", tpl)
    res_ship = _run_sh(
        f'. "{LIB_DIR / "dataset.sh"}"; validate_dataset_name; prepare_dataset_config; printf "%s" "$EFFECTIVE_CONFIG"',
        env={
            "DATASET_NAME": "mygraph",
            "FUSEKI_CONFIG_DIR": str(cfg_dir),
            "FUSEKI_RUN": str(run_dir),
            "REQUIRE_LUCENE": "true",
        },
    )
    assert res_ship.returncode == 0, res_ship.stderr
    ship_rendered = (run_dir / "config.ttl").read_text(encoding="utf-8")
    assert 'fuseki:name "mygraph"' in ship_rendered
    assert '"/fuseki/data/mygraph"' in ship_rendered
    assert '"/fuseki/data/mygraph-lucene"' in ship_rendered
    assert 'text:uidField     "uid"' in ship_rendered

    # 3. Missing text:TextDataset fails closed when REQUIRE_LUCENE=true, passes when false.
    tpl.write_text('fuseki:name "default" .\n', encoding="utf-8")
    res_fail = _run_sh(
        f'. "{LIB_DIR / "dataset.sh"}"; prepare_dataset_config',
        env={
            "DATASET_NAME": "default",
            "FUSEKI_CONFIG_DIR": str(cfg_dir),
            "FUSEKI_RUN": str(run_dir),
            "REQUIRE_LUCENE": "true",
        },
    )
    assert res_fail.returncode != 0
    assert "fulltext indexing is required" in res_fail.stderr

    res_ok = _run_sh(
        f'. "{LIB_DIR / "dataset.sh"}"; prepare_dataset_config',
        env={
            "DATASET_NAME": "default",
            "FUSEKI_CONFIG_DIR": str(cfg_dir),
            "FUSEKI_RUN": str(run_dir),
            "REQUIRE_LUCENE": "false",
        },
    )
    assert res_ok.returncode == 0


# ── lib/auth.sh ──────────────────────────────────────────────────────────────


def test_auth_helper_blocks_shipped_credentials_and_generates_enterprise_shiro_ini(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    base_dir = tmp_path / "run"
    cfg_dir.mkdir()
    base_dir.mkdir()
    shutil.copy(ROOT_DIR / "config" / "shiro.ini", cfg_dir / "shiro.ini")

    base_env = {
        "FUSEKI_CONFIG_DIR": str(cfg_dir),
        "FUSEKI_BASE": str(base_dir),
        "AUTH_MODE": "basic",
        "ALLOW_DEFAULT_CREDENTIALS": "false",
        "ALLOW_UNAUTHENTICATED_PROXY_HEADERS": "false",
        "JWT_ALLOW_INSECURE_HTTP_JWKS": "false",
        "JWT_PRINCIPAL_CLAIM": "sub",
        "JWT_GROUPS_CLAIM": "roles",
        "JWT_AUDIENCE_CLAIM": "aud",
        "JWT_CLOCK_SKEW_SECONDS": "60",
        "JWT_JWKS_CACHE_TTL_SECONDS": "300",
        "PROXY_USER_HEADER": "X-Forwarded-User",
        "PROXY_GROUPS_HEADER": "X-Forwarded-Groups",
        "PROXY_EASYAUTH_HEADER": "X-MS-CLIENT-PRINCIPAL",
        "PROXY_EASYAUTH_GROUPS_CLAIM": "roles",
        "PROXY_AUTH_SHARED_SECRET_HEADER": "X-Proxy-Auth-Secret",
        "TLS_CLIENT_AUTH": "none",
    }

    # Fail-closed on shipped default credentials.
    res_block = _run_sh(f'. "{LIB_DIR / "auth.sh"}"; validate_auth_config', env=base_env)
    assert res_block.returncode != 0
    assert "Refusing to start with shipped default credentials" in res_block.stderr

    # Allowed when ALLOW_DEFAULT_CREDENTIALS=true; basic mode symlinks shiro.ini.
    res_basic = _run_sh(
        f'. "{LIB_DIR / "auth.sh"}"; validate_auth_config; configure_shiro_auth',
        env=base_env | {"ALLOW_DEFAULT_CREDENTIALS": "true"},
    )
    assert res_basic.returncode == 0, res_basic.stderr
    assert (base_dir / "shiro.ini").is_symlink()

    # Hybrid jwt+basic generates 0600 shiro.ini with IsolatedIniRealm + Cognito claim settings.
    (base_dir / "shiro.ini").unlink()
    res_jwt = _run_sh(
        f'. "{LIB_DIR / "auth.sh"}"; validate_auth_config; configure_shiro_auth',
        env=base_env
        | {
            "AUTH_MODE": "jwt+basic",
            "ALLOW_DEFAULT_CREDENTIALS": "true",
            "JWT_JWKS_URL": "https://idp.example/jwks",
            "JWT_ISSUER": "https://idp.example",
            "JWT_AUDIENCE": "fuseki-client-id",
            "JWT_AUDIENCE_CLAIM": "client_id",
            "JWT_REQUIRED_TOKEN_USE": "access",
            "AUTH_ROLE_MAP_ADMIN": "Fuseki.Admin",
        },
    )
    assert res_jwt.returncode == 0, res_jwt.stderr
    generated = base_dir / "shiro.ini"
    assert stat.S_IMODE(generated.stat().st_mode) == 0o600
    text = generated.read_text(encoding="utf-8")
    assert "pwRealm = io.github.jtiemer.pgfuseki.shiro.IsolatedIniRealm" in text
    assert "jwtRealm.audienceClaim = client_id" in text
    assert "jwtRealm.requiredTokenUse = access" in text
    assert "securityManager.realms = $jwtRealm, $pwRealm" in text

    # proxy-header fails closed without mTLS, shared secret, or VLAN opt-in; empty secret file also fails closed.
    res_proxy_fail = _run_sh(
        f'. "{LIB_DIR / "auth.sh"}"; validate_auth_config; configure_shiro_auth',
        env=base_env | {"AUTH_MODE": "proxy-header"},
    )
    assert res_proxy_fail.returncode != 0
    assert "requires TLS_CLIENT_AUTH=need" in res_proxy_fail.stderr

    empty_secret = tmp_path / "empty.secret"
    empty_secret.write_text("   \n", encoding="utf-8")
    res_empty = _run_sh(
        f'. "{LIB_DIR / "auth.sh"}"; validate_auth_config; configure_shiro_auth',
        env=base_env | {"AUTH_MODE": "proxy-header", "PROXY_AUTH_SHARED_SECRET_FILE": str(empty_secret)},
    )
    assert res_empty.returncode != 0
    assert "PROXY_AUTH_SHARED_SECRET_FILE is empty" in res_empty.stderr


# ── lib/tls.sh ───────────────────────────────────────────────────────────────


def test_tls_helper_validation_xml_escaping_and_jetty_generation(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    base_env = {
        "FUSEKI_RUN": str(run_dir),
        "FUSEKI_JETTY_CONFIG": str(tmp_path / "missing-jetty.xml"),
        "ENABLE_TLS": "false",
        "TLS_PORT": "8443",
        "TLS_ALLOW_HTTP": "false",
        "TLS_CLIENT_AUTH": "none",
        "TLS_SNI_HOST_CHECK": "false",
        "TRUST_PROXY_HEADERS": "false",
    }

    # xml_escape escapes all 5 XML metacharacters.
    res_esc = _run_sh(f'. "{LIB_DIR / "tls.sh"}"; xml_escape "a&b<c>d\\"e\'f"')
    assert res_esc.returncode == 0
    assert res_esc.stdout == "a&amp;b&lt;c&gt;d&quot;e&apos;f"

    # TLS_CLIENT_AUTH=need with ENABLE_TLS=false fails closed.
    res_mtls_no_tls = _run_sh(
        f'. "{LIB_DIR / "tls.sh"}"; validate_tls_config',
        env=base_env | {"TLS_CLIENT_AUTH": "need"},
    )
    assert res_mtls_no_tls.returncode != 0
    assert "requires ENABLE_TLS=true" in res_mtls_no_tls.stderr

    # Invalid port fails closed.
    res_port = _run_sh(
        f'. "{LIB_DIR / "tls.sh"}"; validate_tls_config',
        env=base_env | {"TLS_PORT": "70000"},
    )
    assert res_port.returncode != 0
    assert "Invalid TLS_PORT" in res_port.stderr

    # TRUST_PROXY_HEADERS=true generates jetty.xml with ForwardedRequestCustomizer on port 3030 (0600 perms).
    res_proxy = _run_sh(
        f'. "{LIB_DIR / "tls.sh"}"; validate_tls_config; configure_jetty_tls; printf "%s" "$EFFECTIVE_JETTY"',
        env=base_env | {"TRUST_PROXY_HEADERS": "true"},
    )
    assert res_proxy.returncode == 0, res_proxy.stderr
    jetty_xml = run_dir / "jetty.xml"
    assert res_proxy.stdout == str(jetty_xml)
    assert stat.S_IMODE(jetty_xml.stat().st_mode) == 0o600
    xml_text = jetty_xml.read_text(encoding="utf-8")
    assert "ForwardedRequestCustomizer" in xml_text
    assert '<Set name="port">3030</Set>' in xml_text
    assert "SslContextFactory" not in xml_text

    # Keystore + XML-special password generates escaped HTTPS + mTLS jetty.xml.
    ks = tmp_path / "server.p12"
    ts = tmp_path / "trust.jks"
    ks.write_bytes(b"dummy-keystore")
    ts.write_bytes(b"dummy-truststore")
    res_tls = _run_sh(
        f'. "{LIB_DIR / "tls.sh"}"; validate_tls_config; configure_jetty_tls',
        env=base_env
        | {
            "ENABLE_TLS": "true",
            "TLS_PORT": "9443",
            "TLS_CLIENT_AUTH": "need",
            "TLS_KEYSTORE_PATH": str(ks),
            "TLS_KEYSTORE_PASSWORD": 'p&w<"1">',
            "TLS_TRUSTSTORE_PATH": str(ts),
            "TLS_TRUSTSTORE_PASSWORD": "ts'pass",
        },
    )
    assert res_tls.returncode == 0, res_tls.stderr
    tls_xml = jetty_xml.read_text(encoding="utf-8")
    assert '<Set name="KeyStorePassword">p&amp;w&lt;&quot;1&quot;&gt;</Set>' in tls_xml
    assert '<Set name="TrustStorePassword">ts&apos;pass</Set>' in tls_xml
    assert '<Set name="TrustStoreType">JKS</Set>' in tls_xml
    assert '<Set name="NeedClientAuth">true</Set>' in tls_xml
    assert '<Set name="port">9443</Set>' in tls_xml
    assert '<Set name="port">3030</Set>' not in tls_xml

    # Specifying both keystore and PEM fails closed.
    res_both = _run_sh(
        f'. "{LIB_DIR / "tls.sh"}"; validate_tls_config; configure_jetty_tls',
        env=base_env
        | {
            "ENABLE_TLS": "true",
            "TLS_KEYSTORE_PATH": str(ks),
            "TLS_CERT_PATH": str(ks),
            "TLS_KEY_PATH": str(ks),
        },
    )
    assert res_both.returncode != 0
    assert "not both" in res_both.stderr
