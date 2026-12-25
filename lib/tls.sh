# shellcheck shell=sh
# POSIX sh helpers for TLS/mTLS validation, PEM/PKCS12 conversion, and Jetty 12 XML generation.

# Helper: escape XML special characters so passwords/paths never corrupt generated jetty.xml.
xml_escape() {
  printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/"/\&quot;/g' -e "s/'/\&apos;/g"
}

read_secret_or_env() {
  file_path="$1"
  direct_val="$2"
  label="$3"
  if [ -n "$file_path" ]; then
    if [ ! -f "$file_path" ] || [ ! -r "$file_path" ]; then
      echo "ERROR: $label file not found or unreadable: $file_path" >&2
      exit 1
    fi
    tr -d '\r\n' <"$file_path"
  else
    printf '%s' "$direct_val"
  fi
}

validate_tls_config() {
  # Validate transport & proxy booleans/enums fail-closed.
  for bool_pair in \
    "ENABLE_TLS:$ENABLE_TLS" \
    "TLS_ALLOW_HTTP:$TLS_ALLOW_HTTP" \
    "TLS_SNI_HOST_CHECK:$TLS_SNI_HOST_CHECK" \
    "TRUST_PROXY_HEADERS:$TRUST_PROXY_HEADERS"; do
    b_name="${bool_pair%%:*}"
    b_val="${bool_pair#*:}"
    case "$b_val" in
      true | false) ;;
      *)
        echo "ERROR: Invalid $b_name='$b_val' (expected 'true' or 'false')." >&2
        exit 1
        ;;
    esac
  done

  case "$TLS_CLIENT_AUTH" in
    none | want | need) ;;
    *)
      echo "ERROR: Invalid TLS_CLIENT_AUTH='$TLS_CLIENT_AUTH' (expected 'none', 'want', or 'need')." >&2
      exit 1
      ;;
  esac

  if [ "$TLS_CLIENT_AUTH" != "none" ] && [ "$ENABLE_TLS" != "true" ] && [ ! -f "$FUSEKI_JETTY_CONFIG" ]; then
    echo "ERROR: TLS_CLIENT_AUTH='$TLS_CLIENT_AUTH' requires ENABLE_TLS=true (or a custom mounted $FUSEKI_JETTY_CONFIG)." >&2
    exit 1
  fi

  case "$TLS_PORT" in
    '' | *[!0-9]*)
      echo "ERROR: Invalid TLS_PORT='$TLS_PORT' (expected integer 1-65535)." >&2
      exit 1
      ;;
    *)
      if [ "$TLS_PORT" -lt 1 ] || [ "$TLS_PORT" -gt 65535 ]; then
        echo "ERROR: Invalid TLS_PORT='$TLS_PORT' (expected integer 1-65535)." >&2
        exit 1
      fi
      ;;
  esac
}

configure_jetty_tls() {
  EFFECTIVE_JETTY=""
  if [ -f "$FUSEKI_JETTY_CONFIG" ]; then
    EFFECTIVE_JETTY="$FUSEKI_JETTY_CONFIG"
    return
  fi

  if [ "$ENABLE_TLS" != "true" ] && [ "$TRUST_PROXY_HEADERS" != "true" ]; then
    return
  fi

  EFFECTIVE_JETTY="$FUSEKI_RUN/jetty.xml"
  EFF_KEYSTORE_PATH=""
  EFF_KEYSTORE_PASS=""
  EFF_KEYSTORE_TYPE="PKCS12"
  EFF_TRUSTSTORE_PATH=""
  EFF_TRUSTSTORE_PASS=""
  EFF_TRUSTSTORE_TYPE="PKCS12"

  if [ "$ENABLE_TLS" = "true" ]; then
    HAS_KEYSTORE=0
    HAS_PEM=0
    [ -n "${TLS_KEYSTORE_PATH:-}" ] && HAS_KEYSTORE=1
    if [ -n "${TLS_CERT_PATH:-}" ] || [ -n "${TLS_KEY_PATH:-}" ]; then
      HAS_PEM=1
    fi

    if [ "$HAS_KEYSTORE" -eq 1 ] && [ "$HAS_PEM" -eq 1 ]; then
      echo "ERROR: Specify either TLS_KEYSTORE_PATH or TLS_CERT_PATH+TLS_KEY_PATH, not both." >&2
      exit 1
    fi
    if [ "$HAS_KEYSTORE" -eq 0 ] && [ "$HAS_PEM" -eq 0 ]; then
      echo "ERROR: ENABLE_TLS=true requires TLS_KEYSTORE_PATH (+ password) or TLS_CERT_PATH + TLS_KEY_PATH." >&2
      exit 1
    fi

    if [ "$HAS_KEYSTORE" -eq 1 ]; then
      if [ ! -f "$TLS_KEYSTORE_PATH" ] || [ ! -r "$TLS_KEYSTORE_PATH" ]; then
        echo "ERROR: TLS_KEYSTORE_PATH not found or unreadable: $TLS_KEYSTORE_PATH" >&2
        exit 1
      fi
      EFF_KEYSTORE_PASS=$(read_secret_or_env "${TLS_KEYSTORE_PASSWORD_FILE:-}" "${TLS_KEYSTORE_PASSWORD:-}" "TLS_KEYSTORE_PASSWORD_FILE")
      if [ -z "$EFF_KEYSTORE_PASS" ]; then
        echo "ERROR: TLS_KEYSTORE_PATH requires TLS_KEYSTORE_PASSWORD_FILE or TLS_KEYSTORE_PASSWORD." >&2
        exit 1
      fi
      EFF_KEYSTORE_PATH="$TLS_KEYSTORE_PATH"
      if [ -n "${TLS_KEYSTORE_TYPE:-}" ]; then
        EFF_KEYSTORE_TYPE="$TLS_KEYSTORE_TYPE"
      else
        case "$TLS_KEYSTORE_PATH" in
          *.jks | *.JKS) EFF_KEYSTORE_TYPE="JKS" ;;
          *) EFF_KEYSTORE_TYPE="PKCS12" ;;
        esac
      fi
    else
      if [ -z "${TLS_CERT_PATH:-}" ] || [ -z "${TLS_KEY_PATH:-}" ]; then
        echo "ERROR: PEM TLS mode requires both TLS_CERT_PATH and TLS_KEY_PATH." >&2
        exit 1
      fi
      if [ ! -f "$TLS_CERT_PATH" ] || [ ! -r "$TLS_CERT_PATH" ]; then
        echo "ERROR: TLS_CERT_PATH not found or unreadable: $TLS_CERT_PATH" >&2
        exit 1
      fi
      if [ ! -f "$TLS_KEY_PATH" ] || [ ! -r "$TLS_KEY_PATH" ]; then
        echo "ERROR: TLS_KEY_PATH not found or unreadable: $TLS_KEY_PATH" >&2
        exit 1
      fi
      EFF_KEYSTORE_PATH="$FUSEKI_RUN/tls-keystore.p12"
      EFF_KEYSTORE_PASS=$(openssl rand -hex 24)
      EFF_KEYSTORE_TYPE="PKCS12"
      OLD_UMASK=$(umask)
      umask 077
      if [ -n "${TLS_CHAIN_PATH:-}" ]; then
        if [ ! -f "$TLS_CHAIN_PATH" ] || [ ! -r "$TLS_CHAIN_PATH" ]; then
          umask "$OLD_UMASK"
          echo "ERROR: TLS_CHAIN_PATH not found or unreadable: $TLS_CHAIN_PATH" >&2
          exit 1
        fi
        openssl pkcs12 -export \
          -in "$TLS_CERT_PATH" \
          -inkey "$TLS_KEY_PATH" \
          -certfile "$TLS_CHAIN_PATH" \
          -out "$EFF_KEYSTORE_PATH" \
          -passout "pass:$EFF_KEYSTORE_PASS"
      else
        openssl pkcs12 -export \
          -in "$TLS_CERT_PATH" \
          -inkey "$TLS_KEY_PATH" \
          -out "$EFF_KEYSTORE_PATH" \
          -passout "pass:$EFF_KEYSTORE_PASS"
      fi
      umask "$OLD_UMASK"
    fi

    if [ "$TLS_CLIENT_AUTH" != "none" ]; then
      HAS_TRUSTSTORE=0
      HAS_CLIENT_CA=0
      [ -n "${TLS_TRUSTSTORE_PATH:-}" ] && HAS_TRUSTSTORE=1
      [ -n "${TLS_CLIENT_CA_PATH:-}" ] && HAS_CLIENT_CA=1
      if [ "$HAS_TRUSTSTORE" -eq 1 ] && [ "$HAS_CLIENT_CA" -eq 1 ]; then
        echo "ERROR: Specify either TLS_TRUSTSTORE_PATH or TLS_CLIENT_CA_PATH, not both." >&2
        exit 1
      fi
      if [ "$HAS_TRUSTSTORE" -eq 0 ] && [ "$HAS_CLIENT_CA" -eq 0 ]; then
        echo "ERROR: TLS_CLIENT_AUTH='$TLS_CLIENT_AUTH' requires TLS_CLIENT_CA_PATH or TLS_TRUSTSTORE_PATH." >&2
        exit 1
      fi
      if [ "$HAS_TRUSTSTORE" -eq 1 ]; then
        if [ ! -f "$TLS_TRUSTSTORE_PATH" ] || [ ! -r "$TLS_TRUSTSTORE_PATH" ]; then
          echo "ERROR: TLS_TRUSTSTORE_PATH not found or unreadable: $TLS_TRUSTSTORE_PATH" >&2
          exit 1
        fi
        EFF_TRUSTSTORE_PASS=$(read_secret_or_env "${TLS_TRUSTSTORE_PASSWORD_FILE:-}" "${TLS_TRUSTSTORE_PASSWORD:-}" "TLS_TRUSTSTORE_PASSWORD_FILE")
        if [ -z "$EFF_TRUSTSTORE_PASS" ]; then
          echo "ERROR: TLS_TRUSTSTORE_PATH requires TLS_TRUSTSTORE_PASSWORD_FILE or TLS_TRUSTSTORE_PASSWORD." >&2
          exit 1
        fi
        EFF_TRUSTSTORE_PATH="$TLS_TRUSTSTORE_PATH"
        if [ -n "${TLS_TRUSTSTORE_TYPE:-}" ]; then
          EFF_TRUSTSTORE_TYPE="$TLS_TRUSTSTORE_TYPE"
        else
          case "$TLS_TRUSTSTORE_PATH" in
            *.jks | *.JKS) EFF_TRUSTSTORE_TYPE="JKS" ;;
            *) EFF_TRUSTSTORE_TYPE="PKCS12" ;;
          esac
        fi
      else
        if [ ! -f "$TLS_CLIENT_CA_PATH" ] || [ ! -r "$TLS_CLIENT_CA_PATH" ]; then
          echo "ERROR: TLS_CLIENT_CA_PATH not found or unreadable: $TLS_CLIENT_CA_PATH" >&2
          exit 1
        fi
        EFF_TRUSTSTORE_PATH="$FUSEKI_RUN/tls-truststore.p12"
        EFF_TRUSTSTORE_PASS=$(openssl rand -hex 24)
        EFF_TRUSTSTORE_TYPE="PKCS12"
        OLD_UMASK=$(umask)
        umask 077
        rm -f "$EFF_TRUSTSTORE_PATH"
        keytool -importcert -noprompt -trustcacerts \
          -alias "client-ca" \
          -file "$TLS_CLIENT_CA_PATH" \
          -keystore "$EFF_TRUSTSTORE_PATH" \
          -storetype PKCS12 \
          -storepass "$EFF_TRUSTSTORE_PASS" >/dev/null
        umask "$OLD_UMASK"
      fi
    fi
  fi

  OLD_UMASK=$(umask)
  umask 077
  {
    cat <<'XML_HEAD'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE Configure PUBLIC "-//Jetty//Configure//EN" "https://jetty.org/configure_10_0.dtd">
<Configure id="Server" class="org.eclipse.jetty.server.Server">
  <New id="httpConfig" class="org.eclipse.jetty.server.HttpConfiguration">
    <Set name="sendServerVersion">false</Set>
    <Set name="sendDateHeader">false</Set>
XML_HEAD
    if [ "$TRUST_PROXY_HEADERS" = "true" ]; then
      cat <<'XML_FWD'
    <Call name="addCustomizer">
      <Arg><New class="org.eclipse.jetty.server.ForwardedRequestCustomizer"/></Arg>
    </Call>
XML_FWD
    fi
    cat <<'XML_HTTP_END'
  </New>
XML_HTTP_END

    if [ "$ENABLE_TLS" != "true" ] || [ "$TLS_ALLOW_HTTP" = "true" ]; then
      cat <<'XML_HTTP_CONN'
  <Call name="addConnector">
    <Arg>
      <New class="org.eclipse.jetty.server.ServerConnector">
        <Arg name="server"><Ref refid="Server"/></Arg>
        <Arg name="factories">
          <Array type="org.eclipse.jetty.server.ConnectionFactory">
            <Item>
              <New class="org.eclipse.jetty.server.HttpConnectionFactory">
                <Arg name="config"><Ref refid="httpConfig"/></Arg>
              </New>
            </Item>
          </Array>
        </Arg>
        <Set name="port">3030</Set>
      </New>
    </Arg>
  </Call>
XML_HTTP_CONN
    fi

    if [ "$ENABLE_TLS" = "true" ]; then
      ESC_KS_PATH=$(xml_escape "$EFF_KEYSTORE_PATH")
      ESC_KS_PASS=$(xml_escape "$EFF_KEYSTORE_PASS")
      ESC_KS_TYPE=$(xml_escape "$EFF_KEYSTORE_TYPE")
      cat <<XML_HTTPS_CFG
  <New id="httpsConfig" class="org.eclipse.jetty.server.HttpConfiguration">
    <Arg><Ref refid="httpConfig"/></Arg>
    <Call name="addCustomizer">
      <Arg>
        <New class="org.eclipse.jetty.server.SecureRequestCustomizer">
          <Set name="sniRequired">false</Set>
          <Set name="sniHostCheck">${TLS_SNI_HOST_CHECK}</Set>
          <Set name="stsMaxAge">-1</Set>
        </New>
      </Arg>
    </Call>
  </New>
  <New id="sslContextFactory" class="org.eclipse.jetty.util.ssl.SslContextFactory\$Server">
    <Set name="KeyStorePath">${ESC_KS_PATH}</Set>
    <Set name="KeyStorePassword">${ESC_KS_PASS}</Set>
    <Set name="KeyStoreType">${ESC_KS_TYPE}</Set>
    <Set name="IncludeProtocols">
      <Array type="java.lang.String">
        <Item>TLSv1.3</Item>
        <Item>TLSv1.2</Item>
      </Array>
    </Set>
XML_HTTPS_CFG
      if [ "$TLS_CLIENT_AUTH" != "none" ]; then
        ESC_TS_PATH=$(xml_escape "$EFF_TRUSTSTORE_PATH")
        ESC_TS_PASS=$(xml_escape "$EFF_TRUSTSTORE_PASS")
        ESC_TS_TYPE=$(xml_escape "$EFF_TRUSTSTORE_TYPE")
        cat <<XML_MTLS
    <Set name="TrustStorePath">${ESC_TS_PATH}</Set>
    <Set name="TrustStorePassword">${ESC_TS_PASS}</Set>
    <Set name="TrustStoreType">${ESC_TS_TYPE}</Set>
XML_MTLS
        if [ "$TLS_CLIENT_AUTH" = "need" ]; then
          echo '    <Set name="NeedClientAuth">true</Set>'
        else
          echo '    <Set name="WantClientAuth">true</Set>'
        fi
      fi
      cat <<XML_HTTPS_CONN
  </New>
  <Call name="addConnector">
    <Arg>
      <New class="org.eclipse.jetty.server.ServerConnector">
        <Arg name="server"><Ref refid="Server"/></Arg>
        <Arg name="factories">
          <Array type="org.eclipse.jetty.server.ConnectionFactory">
            <Item>
              <New class="org.eclipse.jetty.server.SslConnectionFactory">
                <Arg name="next">http/1.1</Arg>
                <Arg name="sslContextFactory"><Ref refid="sslContextFactory"/></Arg>
              </New>
            </Item>
            <Item>
              <New class="org.eclipse.jetty.server.HttpConnectionFactory">
                <Arg name="config"><Ref refid="httpsConfig"/></Arg>
              </New>
            </Item>
          </Array>
        </Arg>
        <Set name="port">${TLS_PORT}</Set>
      </New>
    </Arg>
  </Call>
XML_HTTPS_CONN
    fi
    echo '</Configure>'
  } >"$EFFECTIVE_JETTY"
  umask "$OLD_UMASK"
}
