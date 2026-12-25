"""Offline contract tests for Apache Shiro 2.2.1 enterprise identity plugin and AUTH_MODE wiring (#29)."""

from pathlib import Path


def test_shiro_auth_java_sources_and_dockerfile_build_contract() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    java_dir = repo_root / "src" / "shiro-auth" / "src" / "io" / "github" / "jtiemer" / "pgfuseki" / "shiro"
    expected_files = {
        "AuthenticatedPrincipal.java",
        "RoleMapper.java",
        "ProxyHeaderToken.java",
        "IsolatedIniRealm.java",
        "JwtAuthorizingRealm.java",
        "ProxyHeaderRealm.java",
        "EnterpriseAuthFilter.java",
    }
    actual_files = {p.name for p in java_dir.glob("*.java")}
    assert expected_files.issubset(actual_files)

    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY src/shiro-auth /tmp/shiro-auth-src" in dockerfile
    assert "pgfuseki-shiro-auth.jar" in dockerfile

    entrypoint = (
        (repo_root / "entrypoint.sh").read_text(encoding="utf-8")
        + "\n"
        + (repo_root / "lib" / "auth.sh").read_text(encoding="utf-8")
    )
    for token in (
        "AUTH_MODE:=basic",
        "basic | jwt | proxy-header | jwt+basic | proxy-header+basic",
        "ALLOW_UNAUTHENTICATED_PROXY_HEADERS:=false",
        "JWT_AUDIENCE_CLAIM:=aud",
        "JWT_REQUIRED_TOKEN_USE:=",
        "JWT_ALLOW_INSECURE_HTTP_JWKS:=false",
        "IsolatedIniRealm",
        "JwtAuthorizingRealm",
        "ProxyHeaderRealm",
        "EnterpriseAuthFilter",
        "pgfuseki-shiro-auth.jar",
        "noSessionCreation",
    ):
        assert token in entrypoint, f"missing expected enterprise auth token in entrypoint.sh: {token}"
