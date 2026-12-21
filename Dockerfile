# --- Stage 1: Build & Download dependencies + Custom JRE ---
FROM docker.io/library/eclipse-temurin:25-jdk-alpine AS builder

# Optional corporate CA certificates: install any valid PEM .crt files into
# Stage 1 OS trust store and stage them for Stage 2 + custom JRE cacerts.
COPY certs/ /tmp/custom-certs/
RUN mkdir -p /tmp/valid-certs \
    && has_certs=0 \
    && for cert in /tmp/custom-certs/*.crt; do \
         [ -f "$cert" ] || continue; \
         if grep -q "BEGIN CERTIFICATE" "$cert"; then \
           cp "$cert" /usr/local/share/ca-certificates/; \
           cp "$cert" /tmp/valid-certs/; \
           has_certs=1; \
         fi; \
       done \
    && if [ "$has_certs" -eq 1 ]; then update-ca-certificates; fi \
    && rm -rf /tmp/custom-certs

ARG FUSEKI_VERSION=6.4.0
ARG JENA_CLI_TOOLS_VERSION=${FUSEKI_VERSION}
ARG FUSEKI_SHA512=ffa1b2253e956f31f08af0dbd5f1f714b50dd4d1a44a2c8a15f559af74e6eefa76c2a338e95d9ca6f4e915db34838eea6ac6d586ddf5f4ee45b6eb5ade38d2ea
ARG JENA_CLI_SHA512=3b4a22a755b19dea841ee2b7ab59c62d32bd9a458a2fedbda29911b11cb64ed8c4752627448da738497ad902c0068fb81097bb6cbb8ce7a4509dedc02bfefa90
ENV FUSEKI_HOME=/fuseki/app \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

#hadolint ignore=DL3018
RUN apk upgrade --no-cache \
    && apk add --no-cache curl tar binutils findutils

# Set default shell option to fail-fast on pipes
SHELL ["/bin/ash", "-eo", "pipefail", "-c"]

# Download (with archive.apache.org fallback), verify SHA-512 checksum, and extract Apache Jena Fuseki
RUN mkdir -p /fuseki \
    && test -n "${FUSEKI_VERSION}" \
    && TARBALL="apache-jena-fuseki-${FUSEKI_VERSION}.tar.gz" \
    && BASE_URL="https://downloads.apache.org/jena/binaries" \
    && if ! curl -fsSL "${BASE_URL}/${TARBALL}" -o "/tmp/${TARBALL}"; then \
         BASE_URL="https://archive.apache.org/dist/jena/binaries"; \
         curl -fsSL "${BASE_URL}/${TARBALL}" -o "/tmp/${TARBALL}"; \
       fi \
    && if [ -n "${FUSEKI_SHA512}" ]; then \
         EXPECTED_SHA512="${FUSEKI_SHA512}"; \
       else \
         curl -fsSL "${BASE_URL}/${TARBALL}.sha512" -o "/tmp/${TARBALL}.sha512"; \
         EXPECTED_SHA512=$(awk '{print $1}' "/tmp/${TARBALL}.sha512"); \
       fi \
    && test "${#EXPECTED_SHA512}" -eq 128 \
    && printf '%s  %s\n' "${EXPECTED_SHA512}" "/tmp/${TARBALL}" | sha512sum -c - \
    && tar -xzf "/tmp/${TARBALL}" -C /tmp \
    && mv "/tmp/apache-jena-fuseki-${FUSEKI_VERSION}" "${FUSEKI_HOME}" \
    && rm -f "/tmp/${TARBALL}" "/tmp/${TARBALL}.sha512"

# Download (with archive.apache.org fallback), verify SHA-512 checksum, and extract Apache Jena CLI Tools
RUN mkdir -p /fuseki/jena-cli \
    && test -n "${JENA_CLI_TOOLS_VERSION}" \
    && TARBALL="apache-jena-${JENA_CLI_TOOLS_VERSION}.tar.gz" \
    && BASE_URL="https://downloads.apache.org/jena/binaries" \
    && if ! curl -fsSL "${BASE_URL}/${TARBALL}" -o "/tmp/${TARBALL}"; then \
         BASE_URL="https://archive.apache.org/dist/jena/binaries"; \
         curl -fsSL "${BASE_URL}/${TARBALL}" -o "/tmp/${TARBALL}"; \
       fi \
    && if [ -n "${JENA_CLI_SHA512}" ]; then \
         EXPECTED_SHA512="${JENA_CLI_SHA512}"; \
       else \
         curl -fsSL "${BASE_URL}/${TARBALL}.sha512" -o "/tmp/${TARBALL}.sha512"; \
         EXPECTED_SHA512=$(awk '{print $1}' "/tmp/${TARBALL}.sha512"); \
       fi \
    && test "${#EXPECTED_SHA512}" -eq 128 \
    && printf '%s  %s\n' "${EXPECTED_SHA512}" "/tmp/${TARBALL}" | sha512sum -c - \
    && tar -xzf "/tmp/${TARBALL}" -C /tmp \
    && mv "/tmp/apache-jena-${JENA_CLI_TOOLS_VERSION}"/* /fuseki/jena-cli/ \
    && rm -f "/tmp/${TARBALL}" "/tmp/${TARBALL}.sha512"

# Prune unnecessary files (Windows scripts, sources, documentation)
RUN find /fuseki -type f \( -name "*.bat" -o -name "*.cmd" -o -name "*.exe" \) -delete \
    && rm -rf /fuseki/app/fuseki-server.bat /fuseki/jena-cli/bat

# Build custom minimal JRE using jdeps + jlink
#hadolint ignore=SC2046
RUN java --list-modules | cut -d'@' -f1 > /tmp/valid_modules.txt \
    && RAW_DEPS=$(jdeps \
      --multi-release 21 \
      --ignore-missing-deps \
      --print-module-deps \
      --recursive \
      $(find /fuseki -name "*.jar") 2>&1 || true) \
    && MODULES=$(echo "$RAW_DEPS" \
      | tr ',' '\n' \
      | grep -oE '^[a-z0-9\._]+$' \
      | grep -F -x -f /tmp/valid_modules.txt \
      | sort -u \
      | paste -sd, -) \
    && echo "Validated JDK modules: ${MODULES}" \
    && jlink \
      --add-modules "${MODULES},jdk.unsupported,jdk.crypto.ec,jdk.zipfs,java.naming,java.security.jgss,java.sql,java.desktop,java.management" \
      --strip-debug \
      --no-man-pages \
      --no-header-files \
      --compress=2 \
      --output /custom-jre \
    && for cert in /tmp/valid-certs/*.crt; do \
         [ -f "$cert" ] || continue; \
         alias_name="custom-$(basename "$cert" .crt)"; \
         keytool -importcert -noprompt -trustcacerts \
           -alias "$alias_name" \
           -file "$cert" \
           -keystore /custom-jre/lib/security/cacerts \
           -storepass changeit; \
       done

# --- Stage 2: Final minimal runtime ---
FROM docker.io/library/alpine:3.25

# Set environment variables
ENV FUSEKI_ROOT=/fuseki \
    FUSEKI_HOME=/fuseki/app \
    FUSEKI_CONFIG_DIR=/fuseki/config \
    FUSEKI_DATA=/fuseki/data \
    FUSEKI_RUN=/fuseki/run \
    JVM_ARGS="-Xms512m -Xmx1g" \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    JENA_HOME=/fuseki/app/jena-cli \
    JAVA_HOME=/custom-jre \
    PATH="/custom-jre/bin:/fuseki/app/jena-cli/bin:${PATH}"

# Propagate optional validated corporate CA certs and install runtime utilities
COPY --from=builder /tmp/valid-certs /tmp/valid-certs
#hadolint ignore=DL3018
RUN has_certs=0 \
    && for cert in /tmp/valid-certs/*.crt; do \
         [ -f "$cert" ] || continue; \
         cat "$cert" >> /etc/ssl/certs/ca-certificates.crt; \
         has_certs=1; \
       done \
    && apk upgrade --no-cache \
    && apk add --no-cache ca-certificates tzdata bash curl \
    && if [ "$has_certs" -eq 1 ]; then \
         cp /tmp/valid-certs/*.crt /usr/local/share/ca-certificates/; \
         update-ca-certificates; \
       fi \
    && rm -rf /tmp/valid-certs

# Create non-privileged user and group with explicit UID/GID
RUN addgroup -g 10001 fuseki && adduser -u 10001 -D -H -G fuseki -h /fuseki -s /sbin/nologin fuseki

# Create folders and set ownership
RUN mkdir -p /fuseki/config /fuseki/data /fuseki/run /fuseki/app \
    && chown -R fuseki:fuseki /fuseki

# Copy custom minimal JRE from builder stage
COPY --from=builder /custom-jre /custom-jre

# Copy Fuseki and Jena CLI installations from builder stage
COPY --from=builder --chown=fuseki:fuseki /fuseki/app /fuseki/app
COPY --from=builder --chown=fuseki:fuseki /fuseki/jena-cli /fuseki/app/jena-cli

# Copy entrypoint and configurations
COPY --chown=fuseki:fuseki entrypoint.sh /entrypoint.sh
COPY --chown=fuseki:fuseki config/config.ttl /fuseki/config/config.ttl
COPY --chown=fuseki:fuseki config/shiro.ini /fuseki/config/shiro.ini
COPY --chown=fuseki:fuseki config/log4j2.xml /fuseki/config/log4j2.xml

# Ensure execution permissions
RUN chmod +x /entrypoint.sh \
    && chmod +x /fuseki/app/jena-cli/bin/*

# Expose port
EXPOSE 3030

# Mark data volume
VOLUME ["/fuseki/data"]

# Run container as non-privileged user
USER 10001:10001

ENTRYPOINT ["/entrypoint.sh"]
