package io.github.jtiemer.pgfuseki.shiro;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.math.BigInteger;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.AlgorithmParameters;
import java.security.KeyFactory;
import java.security.PublicKey;
import java.security.Signature;
import java.security.spec.ECGenParameterSpec;
import java.security.spec.ECParameterSpec;
import java.security.spec.ECPoint;
import java.security.spec.ECPublicKeySpec;
import java.security.spec.RSAPublicKeySpec;
import java.time.Clock;
import java.time.Duration;
import java.util.Base64;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import org.apache.shiro.authc.AuthenticationException;
import org.apache.shiro.authc.AuthenticationInfo;
import org.apache.shiro.authc.AuthenticationToken;
import org.apache.shiro.authc.BearerToken;
import org.apache.shiro.authc.SimpleAuthenticationInfo;
import org.apache.shiro.authz.AuthorizationInfo;
import org.apache.shiro.realm.AuthorizingRealm;
import org.apache.shiro.subject.PrincipalCollection;

/**
 * Stateless Apache Shiro 2.2.1 AuthorizingRealm validating RS256/ES256 OIDC/OAuth2 Bearer JWTs
 * against a remote HTTPS or file-based JWKS endpoint with single-flight coalesced refresh,
 * failure backoff, bounded response size, and dynamic IdP group-to-role mapping.
 */
public final class JwtAuthorizingRealm extends AuthorizingRealm {
    private static final Base64.Decoder B64URL = Base64.getUrlDecoder();
    private static final int MAX_JWKS_BYTES = 1_048_576; // 1 MiB safety cap
    private static final long UNKNOWN_KID_COOLDOWN_SECONDS = 5L;

    private final RoleMapper roleMapper = new RoleMapper();
    private final HttpClient httpClient = HttpClient.newBuilder()
        .connectTimeout(Duration.ofSeconds(10))
        .build();

    private Clock clock = Clock.systemUTC();

    private String jwksUrl = "";
    private String issuer = "";
    private String audience = "";
    private String audienceClaim = "aud";
    private String requiredTokenUse = "";
    private String principalClaim = "sub";
    private String groupsClaim = "roles";
    private long clockSkewSeconds = 60;
    private long jwksCacheTtlSeconds = 300;
    private long jwksFailureBackoffSeconds = 10;
    private boolean allowInsecureHttpJwks = false;

    private volatile Map<String, PublicKey> cachedKeys = Collections.emptyMap();
    private volatile long cacheExpiresAtEpochSec = 0L;
    private volatile long cacheVersion = 0L;
    private volatile long nextAllowedRefreshEpochSec = 0L;

    public JwtAuthorizingRealm() {
        setAuthenticationTokenClass(BearerToken.class);
        setCachingEnabled(false);
    }

    /** Package-private clock injection for deterministic unit tests. */
    void setClock(Clock clock) {
        this.clock = clock == null ? Clock.systemUTC() : clock;
    }

    public void setJwksUrl(String jwksUrl) {
        this.jwksUrl = jwksUrl == null ? "" : jwksUrl.trim();
    }

    public void setIssuer(String issuer) {
        this.issuer = issuer == null ? "" : issuer.trim();
    }

    public void setAudience(String audience) {
        this.audience = audience == null ? "" : audience.trim();
    }

    public void setAudienceClaim(String audienceClaim) {
        if (audienceClaim != null && !audienceClaim.isBlank()) {
            this.audienceClaim = audienceClaim.trim();
        }
    }

    public void setRequiredTokenUse(String requiredTokenUse) {
        this.requiredTokenUse = requiredTokenUse == null ? "" : requiredTokenUse.trim();
    }

    public void setPrincipalClaim(String principalClaim) {
        if (principalClaim != null && !principalClaim.isBlank()) {
            this.principalClaim = principalClaim.trim();
        }
    }

    public void setGroupsClaim(String groupsClaim) {
        if (groupsClaim != null && !groupsClaim.isBlank()) {
            this.groupsClaim = groupsClaim.trim();
        }
    }

    public void setClockSkewSeconds(long clockSkewSeconds) {
        this.clockSkewSeconds = Math.max(0, clockSkewSeconds);
    }

    public void setJwksCacheTtlSeconds(long jwksCacheTtlSeconds) {
        this.jwksCacheTtlSeconds = Math.max(5, jwksCacheTtlSeconds);
    }

    public void setJwksFailureBackoffSeconds(long jwksFailureBackoffSeconds) {
        this.jwksFailureBackoffSeconds = Math.max(1, jwksFailureBackoffSeconds);
    }

    public void setAllowInsecureHttpJwks(boolean allowInsecureHttpJwks) {
        this.allowInsecureHttpJwks = allowInsecureHttpJwks;
    }

    public void setAdminGroups(String csv) {
        roleMapper.setAdminGroups(csv);
    }

    public void setWriteGroups(String csv) {
        roleMapper.setWriteGroups(csv);
    }

    public void setReadGroups(String csv) {
        roleMapper.setReadGroups(csv);
    }

    public void setBackupGroups(String csv) {
        roleMapper.setBackupGroups(csv);
    }

    @Override
    public boolean supports(AuthenticationToken token) {
        return token instanceof BearerToken;
    }

    @Override
    protected AuthenticationInfo doGetAuthenticationInfo(AuthenticationToken token) throws AuthenticationException {
        if (!(token instanceof BearerToken bearer)) {
            return null;
        }
        String rawJwt = bearer.getToken();
        if (rawJwt == null || rawJwt.isBlank()) {
            throw new AuthenticationException("Empty Bearer JWT");
        }
        String[] parts = rawJwt.split("\\.");
        if (parts.length != 3) {
            throw new AuthenticationException("Malformed JWT: expected 3 compact segments");
        }

        JsonObject header = decodeJsonObject(parts[0], "header");
        JsonObject payload = decodeJsonObject(parts[1], "payload");
        byte[] sigBytes;
        try {
            sigBytes = B64URL.decode(parts[2]);
        } catch (IllegalArgumentException exc) {
            throw new AuthenticationException("Invalid base64url JWT signature", exc);
        }

        String alg = getAsString(header, "alg");
        if (!"RS256".equals(alg) && !"ES256".equals(alg)) {
            throw new AuthenticationException("Unsupported or forbidden JWT alg: " + alg);
        }

        String kid = getAsString(header, "kid");
        PublicKey key = resolveKey(kid);
        if (key == null) {
            throw new AuthenticationException("No matching JWKS public key for kid=" + kid);
        }

        byte[] signingInput = (parts[0] + "." + parts[1]).getBytes(StandardCharsets.US_ASCII);
        if (!verifySignature(alg, key, signingInput, sigBytes)) {
            throw new AuthenticationException("JWT cryptographic signature verification failed");
        }

        validateClaims(payload);
        String subject = extractPrincipal(payload);
        Set<String> groups = extractGroups(payload);
        return new SimpleAuthenticationInfo(new AuthenticatedPrincipal(subject, groups), rawJwt, getName());
    }

    @Override
    protected AuthorizationInfo doGetAuthorizationInfo(PrincipalCollection principals) {
        if (principals == null) {
            return null;
        }
        Collection<?> realmPrincipals = principals.fromRealm(getName());
        if (realmPrincipals == null || realmPrincipals.isEmpty()) {
            return null;
        }
        for (Object p : realmPrincipals) {
            if (p instanceof AuthenticatedPrincipal principal) {
                return roleMapper.buildAuthorizationInfo(principal.getGroups());
            }
        }
        return null;
    }

    private void validateClaims(JsonObject payload) {
        long now = clock.instant().getEpochSecond();
        if (!payload.has("exp") || !payload.get("exp").isJsonPrimitive()) {
            throw new AuthenticationException("JWT missing required 'exp' claim");
        }
        long exp = payload.get("exp").getAsLong();
        if (now - clockSkewSeconds >= exp) {
            throw new AuthenticationException("JWT has expired");
        }
        if (payload.has("nbf") && payload.get("nbf").isJsonPrimitive()) {
            long nbf = payload.get("nbf").getAsLong();
            if (now + clockSkewSeconds < nbf) {
                throw new AuthenticationException("JWT is not yet valid (nbf)");
            }
        }
        if (issuer.isEmpty()) {
            throw new AuthenticationException("JwtAuthorizingRealm issuer is not configured");
        }
        String tokIss = getAsString(payload, "iss");
        if (!issuer.equals(tokIss)) {
            throw new AuthenticationException("JWT issuer mismatch");
        }
        if (!requiredTokenUse.isEmpty()) {
            String tokUse = getAsString(payload, "token_use");
            if (!requiredTokenUse.equals(tokUse)) {
                throw new AuthenticationException("JWT token_use mismatch (expected '" + requiredTokenUse + "')");
            }
        }
        if (audience.isEmpty()) {
            throw new AuthenticationException("JwtAuthorizingRealm audience is not configured");
        }
        if (!matchesAudience(payload.get(audienceClaim), audience)) {
            throw new AuthenticationException("JWT audience mismatch on claim '" + audienceClaim + "'");
        }
    }

    private static boolean matchesAudience(JsonElement audEl, String expected) {
        if (audEl == null || audEl.isJsonNull()) {
            return false;
        }
        if (audEl.isJsonPrimitive()) {
            return expected.equals(audEl.getAsString());
        }
        if (audEl.isJsonArray()) {
            for (JsonElement item : audEl.getAsJsonArray()) {
                if (item.isJsonPrimitive() && expected.equals(item.getAsString())) {
                    return true;
                }
            }
        }
        return false;
    }

    private String extractPrincipal(JsonObject payload) {
        String val = getAsString(payload, principalClaim);
        if (val == null || val.isBlank()) {
            val = getAsString(payload, "oid");
        }
        if (val == null || val.isBlank()) {
            val = getAsString(payload, "preferred_username");
        }
        if (val == null || val.isBlank()) {
            throw new AuthenticationException("JWT missing principal claim: " + principalClaim);
        }
        return val;
    }

    private Set<String> extractGroups(JsonObject payload) {
        JsonElement el = payload.get(groupsClaim);
        if (el == null || el.isJsonNull()) {
            return Collections.emptySet();
        }
        Set<String> out = new LinkedHashSet<>();
        if (el.isJsonArray()) {
            JsonArray arr = el.getAsJsonArray();
            for (JsonElement item : arr) {
                if (item.isJsonPrimitive()) {
                    String s = item.getAsString().trim();
                    if (!s.isEmpty()) {
                        out.add(s);
                    }
                }
            }
        } else if (el.isJsonPrimitive()) {
            for (String part : el.getAsString().split("[,;\\s]+")) {
                String trimmed = part.trim();
                if (!trimmed.isEmpty()) {
                    out.add(trimmed);
                }
            }
        }
        return out;
    }

    private PublicKey resolveKey(String kid) {
        long now = clock.instant().getEpochSecond();
        long seenVersion = cacheVersion;
        Map<String, PublicKey> keys = cachedKeys;
        if (now >= cacheExpiresAtEpochSec || keys.isEmpty()) {
            keys = refreshJwksIfNeeded(seenVersion, false);
        }
        PublicKey found = pickKey(keys, kid);
        if (found == null) {
            keys = refreshJwksIfNeeded(cacheVersion, true);
            found = pickKey(keys, kid);
        }
        return found;
    }

    private static PublicKey pickKey(Map<String, PublicKey> keys, String kid) {
        if (kid != null && !kid.isBlank()) {
            return keys.get(kid);
        }
        if (keys.size() == 1) {
            return keys.values().iterator().next();
        }
        return null;
    }

    private synchronized Map<String, PublicKey> refreshJwksIfNeeded(long expectedVersion, boolean forUnknownKid) {
        long now = clock.instant().getEpochSecond();
        // Another thread already refreshed while we waited on the monitor.
        if (cacheVersion != expectedVersion) {
            return cachedKeys;
        }
        if (!forUnknownKid && !cachedKeys.isEmpty() && now < cacheExpiresAtEpochSec) {
            return cachedKeys;
        }
        if (now < nextAllowedRefreshEpochSec) {
            if (!cachedKeys.isEmpty()) {
                return cachedKeys;
            }
            throw new AuthenticationException("JWKS refresh throttled during failure backoff window");
        }
        return doRefreshJwks(now);
    }

    private Map<String, PublicKey> doRefreshJwks(long now) {
        if (jwksUrl.isEmpty()) {
            throw new AuthenticationException("JwtAuthorizingRealm jwksUrl is not configured");
        }
        try {
            URI uri = URI.create(jwksUrl);
            String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
            String body;
            if ("file".equals(scheme)) {
                Path path = Path.of(uri);
                long size = Files.size(path);
                if (size > MAX_JWKS_BYTES) {
                    throw new AuthenticationException("JWKS file exceeds maximum allowed size (" + MAX_JWKS_BYTES + " bytes)");
                }
                body = Files.readString(path, StandardCharsets.UTF_8);
            } else if ("https".equals(scheme) || ("http".equals(scheme) && allowInsecureHttpJwks)) {
                HttpRequest req = HttpRequest.newBuilder(uri)
                    .timeout(Duration.ofSeconds(10))
                    .GET()
                    .build();
                HttpResponse<InputStream> resp = httpClient.send(req, HttpResponse.BodyHandlers.ofInputStream());
                try (InputStream in = resp.body()) {
                    if (resp.statusCode() != 200) {
                        throw new AuthenticationException("JWKS endpoint returned HTTP " + resp.statusCode());
                    }
                    body = readBoundedUtf8(in, MAX_JWKS_BYTES);
                }
            } else {
                throw new AuthenticationException(
                    "Disallowed JWKS URL scheme '" + scheme + "' (expected 'https://' or 'file://')"
                );
            }

            JsonElement root = JsonParser.parseString(body);
            if (!root.isJsonObject()) {
                throw new AuthenticationException("JWKS document root is not a JSON object");
            }
            JsonArray arr = root.getAsJsonObject().getAsJsonArray("keys");
            Map<String, PublicKey> parsed = new HashMap<>();
            if (arr != null) {
                int idx = 0;
                for (JsonElement el : arr) {
                    if (!el.isJsonObject()) {
                        continue;
                    }
                    JsonObject jwk = el.getAsJsonObject();
                    PublicKey pk = parseJwk(jwk);
                    if (pk != null) {
                        String keyId = getAsString(jwk, "kid");
                        parsed.put((keyId != null && !keyId.isBlank()) ? keyId : ("key-" + idx), pk);
                        idx++;
                    }
                }
            }
            if (parsed.isEmpty()) {
                nextAllowedRefreshEpochSec = now + jwksFailureBackoffSeconds;
                throw new AuthenticationException("JWKS document contained zero usable RS256/ES256 verification keys");
            }
            cachedKeys = Collections.unmodifiableMap(parsed);
            cacheExpiresAtEpochSec = now + jwksCacheTtlSeconds;
            nextAllowedRefreshEpochSec = now + UNKNOWN_KID_COOLDOWN_SECONDS;
            cacheVersion++;
            return cachedKeys;
        } catch (AuthenticationException exc) {
            if (nextAllowedRefreshEpochSec <= now) {
                nextAllowedRefreshEpochSec = now + jwksFailureBackoffSeconds;
            }
            throw exc;
        } catch (Exception exc) {
            nextAllowedRefreshEpochSec = now + jwksFailureBackoffSeconds;
            throw new AuthenticationException("Failed to fetch/parse JWKS from " + jwksUrl + ": " + exc.getMessage(), exc);
        }
    }

    private static String readBoundedUtf8(InputStream in, int maxBytes) throws IOException {
        ByteArrayOutputStream baos = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int total = 0;
        int read;
        while ((read = in.read(buf)) != -1) {
            total += read;
            if (total > maxBytes) {
                throw new AuthenticationException("JWKS response exceeds maximum allowed size (" + maxBytes + " bytes)");
            }
            baos.write(buf, 0, read);
        }
        return baos.toString(StandardCharsets.UTF_8);
    }

    private static PublicKey parseJwk(JsonObject jwk) throws Exception {
        String use = getAsString(jwk, "use");
        if (use != null && !use.isBlank() && !"sig".equals(use)) {
            return null;
        }
        String kty = getAsString(jwk, "kty");
        String jwkAlg = getAsString(jwk, "alg");
        if ("RSA".equals(kty)) {
            if (jwkAlg != null && !jwkAlg.isBlank() && !"RS256".equals(jwkAlg)) {
                return null;
            }
            String nStr = getAsString(jwk, "n");
            String eStr = getAsString(jwk, "e");
            if (nStr == null || eStr == null) {
                return null;
            }
            BigInteger n = new BigInteger(1, B64URL.decode(nStr));
            BigInteger e = new BigInteger(1, B64URL.decode(eStr));
            return KeyFactory.getInstance("RSA").generatePublic(new RSAPublicKeySpec(n, e));
        }
        if ("EC".equals(kty) && "P-256".equals(getAsString(jwk, "crv"))) {
            if (jwkAlg != null && !jwkAlg.isBlank() && !"ES256".equals(jwkAlg)) {
                return null;
            }
            String xStr = getAsString(jwk, "x");
            String yStr = getAsString(jwk, "y");
            if (xStr == null || yStr == null) {
                return null;
            }
            BigInteger x = new BigInteger(1, B64URL.decode(xStr));
            BigInteger y = new BigInteger(1, B64URL.decode(yStr));
            AlgorithmParameters params = AlgorithmParameters.getInstance("EC");
            params.init(new ECGenParameterSpec("secp256r1"));
            ECParameterSpec ecSpec = params.getParameterSpec(ECParameterSpec.class);
            return KeyFactory.getInstance("EC").generatePublic(new ECPublicKeySpec(new ECPoint(x, y), ecSpec));
        }
        return null;
    }

    private static boolean verifySignature(String alg, PublicKey key, byte[] signingInput, byte[] signature) {
        try {
            String jcaAlg = "RS256".equals(alg) ? "SHA256withRSA" : "SHA256withECDSAinP1363Format";
            Signature verifier = Signature.getInstance(jcaAlg);
            verifier.initVerify(key);
            verifier.update(signingInput);
            return verifier.verify(signature);
        } catch (Exception exc) {
            return false;
        }
    }

    private static JsonObject decodeJsonObject(String segment, String label) {
        try {
            String json = new String(B64URL.decode(segment), StandardCharsets.UTF_8);
            JsonElement el = JsonParser.parseString(json);
            if (!el.isJsonObject()) {
                throw new AuthenticationException("JWT " + label + " is not a JSON object");
            }
            return el.getAsJsonObject();
        } catch (AuthenticationException exc) {
            throw exc;
        } catch (Exception exc) {
            throw new AuthenticationException("Failed to decode JWT " + label, exc);
        }
    }

    private static String getAsString(JsonObject obj, String key) {
        JsonElement el = obj.get(key);
        if (el == null || el.isJsonNull() || !el.isJsonPrimitive()) {
            return null;
        }
        return el.getAsString();
    }
}
