"""Offline unit tests for TLS/mTLS/DMZ proxy configuration helpers and Caddy preflight (#18)."""

from pathlib import Path

from dep_check import check_caddy_version_warning, resolve_caddy_image_ref


def test_caddy_dep_check_resolution_and_warnings(tmp_path: Path) -> None:
    (tmp_path / "ci-tools.env").write_text("CADDY_VERSION=2.11.9-alpine\n", encoding="utf-8")

    ref, pinned = resolve_caddy_image_ref(tmp_path, env={})
    assert ref == "docker.io/library/caddy:2.11.9-alpine"
    assert pinned == "2.11.9-alpine"

    ov_ref, ov_pinned = resolve_caddy_image_ref(tmp_path, env={"PGFUSEKI_CADDY_IMAGE": "localhost/caddy:custom"})
    assert ov_ref == "localhost/caddy:custom"
    assert ov_pinned == "2.11.9-alpine"

    assert check_caddy_version_warning("v2.11.9 h1:abcdef", pinned_version="2.11.9-alpine") is None
    assert check_caddy_version_warning("v2.12.0 h1:abcdef", pinned_version="2.11.9-alpine") is None

    older = check_caddy_version_warning("v2.9.1 h1:abcdef", pinned_version="2.11.9-alpine")
    assert older is not None and "older than pinned 2.11.9" in older

    too_old = check_caddy_version_warning("v2.6.4 h1:abcdef", pinned_version="2.11.9-alpine")
    assert too_old is not None and "below minimum supported 2.8.0" in too_old

    missing = check_caddy_version_warning(None, pinned_version="2.11.9-alpine")
    assert missing is not None and "Could not determine Caddy version" in missing


def test_dockerfile_and_entrypoint_declare_tls_mtls_and_proxy_contract() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (
        (repo_root / "entrypoint.sh").read_text(encoding="utf-8")
        + "\n"
        + (repo_root / "lib" / "tls.sh").read_text(encoding="utf-8")
    )

    assert "openssl" in dockerfile
    assert "EXPOSE 3030 8443" in dockerfile
    assert "ENABLE_TLS" in dockerfile and "/$/ping" in dockerfile

    for token in (
        "ENABLE_TLS:=false",
        "TLS_PORT:=8443",
        "TLS_CLIENT_AUTH:=none",
        "TRUST_PROXY_HEADERS:=false",
        "ForwardedRequestCustomizer",
        "SecureRequestCustomizer",
        "SslContextFactory",
        "TLSv1.3",
        "TLSv1.2",
        "openssl pkcs12 -export",
        "keytool -importcert",
        "NeedClientAuth",
    ):
        assert token in entrypoint, f"missing expected TLS/proxy token in entrypoint.sh: {token}"
