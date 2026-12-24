#!/usr/bin/env sh
set -eu

: "${FUSEKI_CONFIG_DIR:=/fuseki/config}"
: "${FUSEKI_DATA:=/fuseki/data}"
: "${FUSEKI_BACKUPS:=$FUSEKI_DATA/backups}"
: "${FUSEKI_RUN:=/fuseki/run}"
: "${FUSEKI_HOME:=/fuseki/app}"
: "${REQUIRE_LUCENE:=true}"
: "${ALLOW_DEFAULT_CREDENTIALS:=false}"
: "${DATASET_NAME:=default}"
: "${ENABLE_TLS:=false}"
: "${TLS_PORT:=8443}"
: "${TLS_ALLOW_HTTP:=false}"
: "${TLS_CLIENT_AUTH:=none}"
: "${TLS_SNI_HOST_CHECK:=false}"
: "${TRUST_PROXY_HEADERS:=false}"
: "${FUSEKI_JETTY_CONFIG:=$FUSEKI_CONFIG_DIR/jetty.xml}"
: "${AUTH_MODE:=basic}"
: "${JWT_PRINCIPAL_CLAIM:=sub}"
: "${JWT_GROUPS_CLAIM:=roles}"
: "${JWT_AUDIENCE_CLAIM:=aud}"
: "${JWT_REQUIRED_TOKEN_USE:=}"
: "${JWT_CLOCK_SKEW_SECONDS:=60}"
: "${JWT_JWKS_CACHE_TTL_SECONDS:=300}"
: "${JWT_ALLOW_INSECURE_HTTP_JWKS:=false}"
: "${PROXY_USER_HEADER:=X-Forwarded-User}"
: "${PROXY_GROUPS_HEADER:=X-Forwarded-Groups}"
: "${PROXY_EASYAUTH_HEADER:=X-MS-CLIENT-PRINCIPAL}"
: "${PROXY_EASYAUTH_GROUPS_CLAIM:=roles}"
: "${PROXY_AUTH_SHARED_SECRET_HEADER:=X-Proxy-Auth-Secret}"
: "${ALLOW_UNAUTHENTICATED_PROXY_HEADERS:=false}"

if [ -z "${ENTRYPOINT_LIB_DIR:-}" ]; then
  SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
  if [ -d "$SCRIPT_DIR/lib" ] && [ -f "$SCRIPT_DIR/lib/auth.sh" ]; then
    ENTRYPOINT_LIB_DIR="$SCRIPT_DIR/lib"
  else
    ENTRYPOINT_LIB_DIR="/fuseki/lib"
  fi
fi

# shellcheck disable=SC1091
. "$ENTRYPOINT_LIB_DIR/dataset.sh"
# shellcheck disable=SC1091
. "$ENTRYPOINT_LIB_DIR/auth.sh"
# shellcheck disable=SC1091
. "$ENTRYPOINT_LIB_DIR/tls.sh"

EFFECTIVE_CONFIG=""
EFFECTIVE_JETTY=""

validate_dataset_name
validate_auth_config
validate_tls_config

mkdir -p "$FUSEKI_DATA" "$FUSEKI_RUN" "$FUSEKI_BACKUPS"
export FUSEKI_BASE="${FUSEKI_BASE:-$FUSEKI_RUN}"
mkdir -p "$FUSEKI_BASE/extra"
if [ -f "$FUSEKI_HOME/pgfuseki-shiro-auth.jar" ]; then
  ln -sf "$FUSEKI_HOME/pgfuseki-shiro-auth.jar" "$FUSEKI_BASE/extra/pgfuseki-shiro-auth.jar"
fi
ln -sfn "$FUSEKI_BACKUPS" "$FUSEKI_BASE/backups"

configure_shiro_auth
prepare_dataset_config
configure_jetty_tls

# Set logging and JVM memory flags so they can be overridden by environment variables.
export LOGGING="${LOGGING:-"-Dlog4j.configurationFile=$FUSEKI_CONFIG_DIR/log4j2.xml"}"
export JVM_ARGS="${JVM_ARGS:-"-XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0"}"

# Keep runtime config paths explicit so mounted files can replace defaults.
# No --localhost flag: Fuseki listens on all interfaces by default when using --config.
if [ -n "$EFFECTIVE_JETTY" ]; then
  exec "$FUSEKI_HOME/fuseki-server" \
    --config="$EFFECTIVE_CONFIG" \
    --jetty="$EFFECTIVE_JETTY"
else
  exec "$FUSEKI_HOME/fuseki-server" \
    --config="$EFFECTIVE_CONFIG" \
    --port=3030
fi
