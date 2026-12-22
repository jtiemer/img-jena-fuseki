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

# Validate DATASET_NAME against a strict allowlist to prevent path traversal or Turtle injection.
case "$DATASET_NAME" in
  '' | [!A-Za-z0-9]* | *[!A-Za-z0-9_-]*)
    echo "ERROR: Invalid DATASET_NAME '$DATASET_NAME'. Must match ^[A-Za-z0-9][A-Za-z0-9_-]*\$." >&2
    exit 1
    ;;
esac

FUSEKI_CONFIG="$FUSEKI_CONFIG_DIR/config.ttl"
FUSEKI_SHIRO="$FUSEKI_CONFIG_DIR/shiro.ini"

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

if [ -f "$FUSEKI_SHIRO" ] \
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

mkdir -p "$FUSEKI_DATA" "$FUSEKI_RUN" "$FUSEKI_BACKUPS"
export FUSEKI_BASE="${FUSEKI_BASE:-$FUSEKI_RUN}"
ln -sf "$FUSEKI_SHIRO" "$FUSEKI_BASE/shiro.ini"
ln -sfn "$FUSEKI_BACKUPS" "$FUSEKI_BASE/backups"

EFFECTIVE_CONFIG="$FUSEKI_CONFIG"
if [ -f "$FUSEKI_CONFIG" ]; then
  # shellcheck disable=SC2016
  if grep -Fq '${DATASET_NAME}' "$FUSEKI_CONFIG"; then
    EFFECTIVE_CONFIG="$FUSEKI_RUN/config.ttl"
    sed "s|\${DATASET_NAME}|$DATASET_NAME|g" "$FUSEKI_CONFIG" >"$EFFECTIVE_CONFIG"
  elif [ "$DATASET_NAME" != "default" ]; then
    if grep -Fq 'fuseki:name "default"' "$FUSEKI_CONFIG"; then
      EFFECTIVE_CONFIG="$FUSEKI_RUN/config.ttl"
      sed \
        -e "s|fuseki:name \"default\"|fuseki:name \"$DATASET_NAME\"|g" \
        -e "s|\"/fuseki/data/default\"|\"/fuseki/data/$DATASET_NAME\"|g" \
        -e "s|\"/fuseki/data/default-lucene\"|\"/fuseki/data/${DATASET_NAME}-lucene\"|g" \
        "$FUSEKI_CONFIG" >"$EFFECTIVE_CONFIG"
    else
      # shellcheck disable=SC2016
      echo "WARNING: DATASET_NAME='$DATASET_NAME' ignored because $FUSEKI_CONFIG contains neither '\${DATASET_NAME}' nor 'fuseki:name \"default\"'." >&2
    fi
  fi
fi

if [ "$REQUIRE_LUCENE" = "true" ] && ! grep -q "text:TextDataset" "$EFFECTIVE_CONFIG"; then
  echo "ERROR: fulltext indexing is required by default. Mount a config with text:TextDataset or set REQUIRE_LUCENE=false." >&2
  exit 1
fi

# Set logging and JVM memory flags so they can be overridden by environment variables.
export LOGGING="${LOGGING:-"-Dlog4j.configurationFile=$FUSEKI_CONFIG_DIR/log4j2.xml"}"
export JVM_ARGS="${JVM_ARGS:-"-XX:InitialRAMPercentage=25.0 -XX:MaxRAMPercentage=75.0"}"

# Keep runtime config paths explicit so mounted files can replace defaults.
# No --localhost flag: Fuseki listens on all interfaces by default when using --config.
exec "$FUSEKI_HOME/fuseki-server" \
  --config="$EFFECTIVE_CONFIG" \
  --port=3030
