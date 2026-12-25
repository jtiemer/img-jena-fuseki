# shellcheck shell=sh
# POSIX sh helpers for Shiro authentication validation, default-credential blocking, and shiro.ini generation.

# Shipped development-only password hashes for 'change-me'. Fail closed unless
# explicitly opted in via ALLOW_DEFAULT_CREDENTIALS=true.
# shellcheck disable=SC2016
SHIPPED_ADMIN_HASH='$shiro1$SHA-256$500000$3gwefyChkjZDdP++vJBS4w==$yV7M3qz7Skwy8ZVj5gW8djtJlwqyQ7fMF4ggT6MrLuk='
# shellcheck disable=SC2016
SHIPPED_RW_USER_HASH='$shiro1$SHA-256$500000$4o61rpqd070zmPmp6vQCsA==$6shSiM/6LtSz4ktqhmVJ05psJQFeaFDC1R9VbKO1gqM='
# shellcheck disable=SC2016
SHIPPED_RO_USER_HASH='$shiro1$SHA-256$500000$CzR4y9ufIZECvk4whWwFpA==$P08ig249mkPg86dw0DUCCYOUd9EMf+a+RRoQbOS1HA8='
# shellcheck disable=SC2016
SHIPPED_BACKUP_USER_HASH='$shiro1$SHA-256$500000$IBoDKaFSXfkT33XMK9ITOw==$JsUybrNZUmW6L78SeK582MlKF1T7ZRmIQfkx/2dQ5XI='

validate_auth_config() {
  : "${FUSEKI_SHIRO:=$FUSEKI_CONFIG_DIR/shiro.ini}"
  case "$AUTH_MODE" in
    basic | jwt | proxy-header | jwt+basic | proxy-header+basic) ;;
    *)
      echo "ERROR: Invalid AUTH_MODE='$AUTH_MODE' (expected basic, jwt, proxy-header, jwt+basic, or proxy-header+basic)." >&2
      exit 1
      ;;
  esac

  case "$ALLOW_UNAUTHENTICATED_PROXY_HEADERS" in
    true | false) ;;
    *)
      echo "ERROR: Invalid ALLOW_UNAUTHENTICATED_PROXY_HEADERS='$ALLOW_UNAUTHENTICATED_PROXY_HEADERS' (expected 'true' or 'false')." >&2
      exit 1
      ;;
  esac

  case "$JWT_ALLOW_INSECURE_HTTP_JWKS" in
    true | false) ;;
    *)
      echo "ERROR: Invalid JWT_ALLOW_INSECURE_HTTP_JWKS='$JWT_ALLOW_INSECURE_HTTP_JWKS' (expected 'true' or 'false')." >&2
      exit 1
      ;;
  esac

  USES_BASIC_AUTH=0
  case "$AUTH_MODE" in
    basic | jwt+basic | proxy-header+basic) USES_BASIC_AUTH=1 ;;
  esac

  if [ "$USES_BASIC_AUTH" -eq 1 ] && [ -f "$FUSEKI_SHIRO" ] \
    && { grep -Fq "$SHIPPED_ADMIN_HASH" "$FUSEKI_SHIRO" \
      || grep -Fq "$SHIPPED_RW_USER_HASH" "$FUSEKI_SHIRO" \
      || grep -Fq "$SHIPPED_RO_USER_HASH" "$FUSEKI_SHIRO" \
      || grep -Fq "$SHIPPED_BACKUP_USER_HASH" "$FUSEKI_SHIRO"; }; then
    if [ "$ALLOW_DEFAULT_CREDENTIALS" != "true" ]; then
      echo "ERROR: Refusing to start with shipped default credentials in $FUSEKI_SHIRO." >&2
      echo "Mount a custom shiro.ini with unique salted password hashes, or set ALLOW_DEFAULT_CREDENTIALS=true for local development." >&2
      exit 1
    fi
    echo "WARNING: Starting with shipped default credentials (ALLOW_DEFAULT_CREDENTIALS=true). Do not use in production." >&2
  fi
}

configure_shiro_auth() {
  : "${FUSEKI_SHIRO:=$FUSEKI_CONFIG_DIR/shiro.ini}"
  if [ "$AUTH_MODE" = "basic" ]; then
    ln -sf "$FUSEKI_SHIRO" "$FUSEKI_BASE/shiro.ini"
    return
  fi

  ALLOW_JWT_FLAG="false"
  ALLOW_PROXY_FLAG="false"
  ALLOW_BASIC_FLAG="false"
  REALM_LIST=""

  case "$AUTH_MODE" in
    jwt | jwt+basic)
      ALLOW_JWT_FLAG="true"
      if [ -z "${JWT_JWKS_URL:-}" ] || [ -z "${JWT_ISSUER:-}" ] || [ -z "${JWT_AUDIENCE:-}" ]; then
        echo "ERROR: AUTH_MODE='$AUTH_MODE' requires JWT_JWKS_URL, JWT_ISSUER, and JWT_AUDIENCE." >&2
        exit 1
      fi
      REALM_LIST="\$jwtRealm"
      ;;
  esac

  case "$AUTH_MODE" in
    proxy-header | proxy-header+basic)
      ALLOW_PROXY_FLAG="true"
      HAS_PROXY_SECRET=0
      if [ -n "${PROXY_AUTH_SHARED_SECRET_FILE:-}" ] || [ -n "${PROXY_AUTH_SHARED_SECRET:-}" ]; then
        HAS_PROXY_SECRET=1
      fi
      if [ "$TLS_CLIENT_AUTH" != "need" ] && [ "$HAS_PROXY_SECRET" -eq 0 ] && [ "$ALLOW_UNAUTHENTICATED_PROXY_HEADERS" != "true" ]; then
        echo "ERROR: AUTH_MODE='$AUTH_MODE' requires TLS_CLIENT_AUTH=need (mTLS), PROXY_AUTH_SHARED_SECRET_FILE/PROXY_AUTH_SHARED_SECRET, or explicit ALLOW_UNAUTHENTICATED_PROXY_HEADERS=true for VLAN-isolated DMZs." >&2
        exit 1
      fi
      if [ -n "${PROXY_AUTH_SHARED_SECRET_FILE:-}" ]; then
        if [ ! -f "$PROXY_AUTH_SHARED_SECRET_FILE" ] || [ ! -r "$PROXY_AUTH_SHARED_SECRET_FILE" ]; then
          echo "ERROR: PROXY_AUTH_SHARED_SECRET_FILE not found or unreadable: $PROXY_AUTH_SHARED_SECRET_FILE" >&2
          exit 1
        fi
        if [ -z "$(tr -d '[:space:]' <"$PROXY_AUTH_SHARED_SECRET_FILE")" ]; then
          echo "ERROR: PROXY_AUTH_SHARED_SECRET_FILE is empty: $PROXY_AUTH_SHARED_SECRET_FILE" >&2
          exit 1
        fi
      fi
      REALM_LIST="${REALM_LIST:+$REALM_LIST, }\$proxyRealm"
      ;;
  esac

  if [ "$USES_BASIC_AUTH" -eq 1 ]; then
    ALLOW_BASIC_FLAG="true"
    REALM_LIST="${REALM_LIST:+$REALM_LIST, }\$pwRealm"
  fi

  REQUIRE_MTLS_FLAG="false"
  if [ "$TLS_CLIENT_AUTH" = "need" ]; then
    REQUIRE_MTLS_FLAG="true"
  fi

  OLD_UMASK=$(umask)
  umask 077
  {
    echo "[main]"
    echo "enterpriseAuth = io.github.jtiemer.pgfuseki.shiro.EnterpriseAuthFilter"
    echo "enterpriseAuth.allowJwt = $ALLOW_JWT_FLAG"
    echo "enterpriseAuth.allowProxyHeaders = $ALLOW_PROXY_FLAG"
    echo "enterpriseAuth.allowBasic = $ALLOW_BASIC_FLAG"
    echo "enterpriseAuth.userHeader = $PROXY_USER_HEADER"
    echo "enterpriseAuth.groupsHeader = $PROXY_GROUPS_HEADER"
    echo "enterpriseAuth.easyAuthHeader = $PROXY_EASYAUTH_HEADER"
    echo "enterpriseAuth.easyAuthGroupsClaim = $PROXY_EASYAUTH_GROUPS_CLAIM"
    echo "enterpriseAuth.requireClientCert = $REQUIRE_MTLS_FLAG"
    echo "enterpriseAuth.allowUnauthenticatedProxyHeaders = $ALLOW_UNAUTHENTICATED_PROXY_HEADERS"
    echo "enterpriseAuth.sharedSecretHeader = $PROXY_AUTH_SHARED_SECRET_HEADER"
    if [ -n "${PROXY_AUTH_SHARED_SECRET_FILE:-}" ]; then
      echo "enterpriseAuth.sharedSecretFile = $PROXY_AUTH_SHARED_SECRET_FILE"
    elif [ -n "${PROXY_AUTH_SHARED_SECRET:-}" ]; then
      echo "enterpriseAuth.sharedSecret = $PROXY_AUTH_SHARED_SECRET"
    fi

    if [ "$ALLOW_JWT_FLAG" = "true" ]; then
      echo "jwtRealm = io.github.jtiemer.pgfuseki.shiro.JwtAuthorizingRealm"
      echo "jwtRealm.jwksUrl = $JWT_JWKS_URL"
      echo "jwtRealm.issuer = $JWT_ISSUER"
      echo "jwtRealm.audience = $JWT_AUDIENCE"
      echo "jwtRealm.audienceClaim = $JWT_AUDIENCE_CLAIM"
      [ -n "${JWT_REQUIRED_TOKEN_USE:-}" ] && echo "jwtRealm.requiredTokenUse = $JWT_REQUIRED_TOKEN_USE"
      echo "jwtRealm.principalClaim = $JWT_PRINCIPAL_CLAIM"
      echo "jwtRealm.groupsClaim = $JWT_GROUPS_CLAIM"
      echo "jwtRealm.clockSkewSeconds = $JWT_CLOCK_SKEW_SECONDS"
      echo "jwtRealm.jwksCacheTtlSeconds = $JWT_JWKS_CACHE_TTL_SECONDS"
      echo "jwtRealm.allowInsecureHttpJwks = $JWT_ALLOW_INSECURE_HTTP_JWKS"
      [ -n "${AUTH_ROLE_MAP_ADMIN:-}" ] && echo "jwtRealm.adminGroups = $AUTH_ROLE_MAP_ADMIN"
      [ -n "${AUTH_ROLE_MAP_WRITE:-}" ] && echo "jwtRealm.writeGroups = $AUTH_ROLE_MAP_WRITE"
      [ -n "${AUTH_ROLE_MAP_READ:-}" ] && echo "jwtRealm.readGroups = $AUTH_ROLE_MAP_READ"
      [ -n "${AUTH_ROLE_MAP_BACKUP:-}" ] && echo "jwtRealm.backupGroups = $AUTH_ROLE_MAP_BACKUP"
    fi

    if [ "$ALLOW_PROXY_FLAG" = "true" ]; then
      echo "proxyRealm = io.github.jtiemer.pgfuseki.shiro.ProxyHeaderRealm"
      [ -n "${AUTH_ROLE_MAP_ADMIN:-}" ] && echo "proxyRealm.adminGroups = $AUTH_ROLE_MAP_ADMIN"
      [ -n "${AUTH_ROLE_MAP_WRITE:-}" ] && echo "proxyRealm.writeGroups = $AUTH_ROLE_MAP_WRITE"
      [ -n "${AUTH_ROLE_MAP_READ:-}" ] && echo "proxyRealm.readGroups = $AUTH_ROLE_MAP_READ"
      [ -n "${AUTH_ROLE_MAP_BACKUP:-}" ] && echo "proxyRealm.backupGroups = $AUTH_ROLE_MAP_BACKUP"
    fi

    if [ "$USES_BASIC_AUTH" -eq 1 ]; then
      echo "passwordService = org.apache.shiro.authc.credential.DefaultPasswordService"
      echo "passwordMatcher = org.apache.shiro.authc.credential.PasswordMatcher"
      echo "passwordMatcher.passwordService = \$passwordService"
      echo "pwRealm = io.github.jtiemer.pgfuseki.shiro.IsolatedIniRealm"
      echo "pwRealm.credentialsMatcher = \$passwordMatcher"
      echo "pwRealm.resourcePath = file:$FUSEKI_SHIRO"
    fi

    echo "securityManager.realms = $REALM_LIST"
    cat <<'SHIRO_URLS'

[urls]
/$/ping = anon
/$/** = noSessionCreation, enterpriseAuth, roles[admin]
/*/query = noSessionCreation, enterpriseAuth, perms[sparql:query]
/*/get = noSessionCreation, enterpriseAuth, perms[gsp:read]
/*/shacl = noSessionCreation, enterpriseAuth, perms[shacl:validate]
/*/update = noSessionCreation, enterpriseAuth, perms[sparql:update]
/*/data = noSessionCreation, enterpriseAuth, perms[gsp:write]
/** = noSessionCreation, enterpriseAuth, roles[admin]
SHIRO_URLS
  } >"$FUSEKI_BASE/shiro.ini"
  umask "$OLD_UMASK"
}
