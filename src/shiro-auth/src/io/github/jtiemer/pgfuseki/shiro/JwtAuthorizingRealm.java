package io.github.jtiemer.pgfuseki.shiro;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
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
import java.time.Duration;
import java.time.Instant;
import java.util.Base64;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashSet;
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
 * against a remote or file-based JWKS endpoint and dynamically mapping IdP groups/roles.
 */
public final class JwtAuthorizingRealm extends AuthorizingRealm {
    private static final Base64.Decoder B64URL = Base64.getUrlDecoder();

    private final RoleMapper roleMapper = new RoleMapper();
    private final HttpClient httpClient = HttpClient.newBuilder()
        .connectTimeout(Duration.ofSeconds(10))
        .build();

    private String jwksUrl = "";
    private String issuer = "";
    private String audience = "";
    private String principalClaim = "sub";
    private String groupsClaim = "roles";
    private long clockSkewSeconds = 60;
    private long jwksCacheTtlSeconds = 300;

    private volatile Map<String, PublicKey> cachedKeys = Collections.emptyMap();
    private volatile long cacheExpiresAtEpochSec = 0L;
    private volatile long lastRefreshAttemptEpochSec = 0L;

    public JwtAuthorizingRealm() {
        setAuthenticationTokenClass(BearerToken.class);
        setCachingEnabled(false);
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
        AuthenticatedPrincipal principal = principals.oneByType(AuthenticatedPrincipal.class);
        if (principal == null) {
            return null;
        }
        return roleMapper.buildAuthorizationInfo(principal.getGroups());
    }

    private void validateClaims(JsonObject payload) {
        long now = Instant.now().getEpochSecond();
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
        if (audience.isEmpty()) {
            throw new AuthenticationException("JwtAuthorizingRealm audience is not configured");
        }
        if (!matchesAudience(payload.get("aud"), audience)) {
            throw new AuthenticationException("JWT audience mismatch");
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
        long now = Instant.now().getEpochSecond();
        Map<String, PublicKey> keys = cachedKeys;
        if (now >= cacheExpiresAtEpochSec || keys.isEmpty()) {
            keys = refreshJwks(now);
        }
        PublicKey found = pickKey(keys, kid);
        if (found == null && (now - lastRefreshAttemptEpochSec) >= 5) {
            keys = refreshJwks(now);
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

    private synchronized Map<String, PublicKey> refreshJwks(long now) {
        if (jwksUrl.isEmpty()) {
            throw new AuthenticationException("JwtAuthorizingRealm jwksUrl is not configured");
        }
        lastRefreshAttemptEpochSec = now;
        try {
            String body;
            if (jwksUrl.startsWith("file://")) {
                body = Files.readString(Path.of(URI.create(jwksUrl)), StandardCharsets.UTF_8);
            } else {
                HttpRequest req = HttpRequest.newBuilder(URI.create(jwksUrl))
                    .timeout(Duration.ofSeconds(10))
                    .GET()
                    .build();
                HttpResponse<String> resp = httpClient.send(req, HttpResponse.BodyHandlers.ofString());
                if (resp.statusCode() != 200) {
                    throw new AuthenticationException("JWKS endpoint returned HTTP " + resp.statusCode());
                }
                body = resp.body();
            }
            JsonObject doc = JsonParser.parseString(body).getAsJsonObject();
            JsonArray arr = doc.getAsJsonArray("keys");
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
            cachedKeys = Collections.unmodifiableMap(parsed);
            cacheExpiresAtEpochSec = now + jwksCacheTtlSeconds;
            return cachedKeys;
        } catch (AuthenticationException exc) {
            throw exc;
        } catch (Exception exc) {
            throw new AuthenticationException("Failed to fetch/parse JWKS from " + jwksUrl + ": " + exc.getMessage(), exc);
        }
    }

    private static PublicKey parseJwk(JsonObject jwk) throws Exception {
        String kty = getAsString(jwk, "kty");
        if ("RSA".equals(kty)) {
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
