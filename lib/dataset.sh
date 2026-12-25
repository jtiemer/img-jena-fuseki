# shellcheck shell=sh
# POSIX sh helpers for DATASET_NAME validation, config.ttl rendering, and Lucene verification.

validate_dataset_name() {
  # Validate DATASET_NAME against a strict allowlist to prevent path traversal or Turtle injection.
  case "$DATASET_NAME" in
    '' | [!A-Za-z0-9]* | *[!A-Za-z0-9_-]*)
      echo "ERROR: Invalid DATASET_NAME '$DATASET_NAME'. Must match ^[A-Za-z0-9][A-Za-z0-9_-]*\$." >&2
      exit 1
      ;;
  esac
}

prepare_dataset_config() {
  : "${FUSEKI_CONFIG:=$FUSEKI_CONFIG_DIR/config.ttl}"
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
}
