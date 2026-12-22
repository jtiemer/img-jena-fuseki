package io.github.jtiemer.pgfuseki.shiro;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import jakarta.servlet.ServletRequest;
import jakarta.servlet.ServletResponse;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.cert.X509Certificate;
import java.util.Base64;
import java.util.LinkedHashSet;
import java.util.Set;
import org.apache.shiro.authc.AuthenticationException;
import org.apache.shiro.authc.AuthenticationToken;
import org.apache.shiro.authc.BearerToken;
import org.apache.shiro.authc.UsernamePasswordToken;
import org.apache.shiro.web.filter.authc.AuthenticatingFilter;
import org.apache.shiro.web.util.WebUtils;

/**
 * Stateless Shiro 2.2.1 AuthenticatingFilter supporting configurable JWT Bearer,
 * proxy-header (standard X-Forwarded-* and Azure EasyAuth X-MS-CLIENT-PRINCIPAL),
 * and hybrid Basic Auth dispatch with fail-closed proxy trust enforcement.
 */
public final class EnterpriseAuthFilter extends AuthenticatingFilter {
    private boolean allowJwt = false;
    private boolean allowProxyHeaders = false;
    private boolean allowBasic = false;

    private String userHeader = "X-Forwarded-User";
    private String groupsHeader = "X-Forwarded-Groups";
    private String easyAuthHeader = "X-MS-CLIENT-PRINCIPAL";
    private String easyAuthGroupsClaim = "roles";

    private boolean requireClientCert = false;
    private boolean allowUnauthenticatedProxyHeaders = false;
    private String sharedSecretHeader = "X-Proxy-Auth-Secret";
    private String sharedSecret = "";
    private String sharedSecretFile = "";

    public void setAllowJwt(boolean allowJwt) {
        this.allowJwt = allowJwt;
    }

    public void setAllowProxyHeaders(boolean allowProxyHeaders) {
        this.allowProxyHeaders = allowProxyHeaders;
    }

    public void setAllowBasic(boolean allowBasic) {
        this.allowBasic = allowBasic;
    }

    public void setUserHeader(String userHeader) {
        if (userHeader != null && !userHeader.isBlank()) {
            this.userHeader = userHeader.trim();
        }
    }

    public void setGroupsHeader(String groupsHeader) {
        if (groupsHeader != null && !groupsHeader.isBlank()) {
            this.groupsHeader = groupsHeader.trim();
        }
    }

    public void setEasyAuthHeader(String easyAuthHeader) {
        if (easyAuthHeader != null && !easyAuthHeader.isBlank()) {
            this.easyAuthHeader = easyAuthHeader.trim();
        }
    }

    public void setEasyAuthGroupsClaim(String easyAuthGroupsClaim) {
        if (easyAuthGroupsClaim != null && !easyAuthGroupsClaim.isBlank()) {
            this.easyAuthGroupsClaim = easyAuthGroupsClaim.trim();
        }
    }

    public void setRequireClientCert(boolean requireClientCert) {
        this.requireClientCert = requireClientCert;
    }

    public void setAllowUnauthenticatedProxyHeaders(boolean allowUnauthenticatedProxyHeaders) {
        this.allowUnauthenticatedProxyHeaders = allowUnauthenticatedProxyHeaders;
    }

    public void setSharedSecretHeader(String sharedSecretHeader) {
        if (sharedSecretHeader != null && !sharedSecretHeader.isBlank()) {
            this.sharedSecretHeader = sharedSecretHeader.trim();
        }
    }

    public void setSharedSecret(String sharedSecret) {
        this.sharedSecret = sharedSecret == null ? "" : sharedSecret.trim();
    }

    public void setSharedSecretFile(String sharedSecretFile) {
        this.sharedSecretFile = sharedSecretFile == null ? "" : sharedSecretFile.trim();
    }

    @Override
    protected boolean isAccessAllowed(ServletRequest request, ServletResponse response, Object mappedValue) {
        // Always authenticate per-request (stateless API; never reuse stale sessions).
        return false;
    }

    @Override
    protected boolean onAccessDenied(ServletRequest request, ServletResponse response) throws Exception {
        AuthenticationToken token;
        try {
            token = createToken(request, response);
        } catch (AuthenticationException exc) {
            sendUnauthorized(response);
            return false;
        }
        if (token == null) {
            sendUnauthorized(response);
            return false;
        }
        return executeLogin(request, response);
    }

    @Override
    protected boolean onLoginFailure(
        AuthenticationToken token,
        AuthenticationException e,
        ServletRequest request,
        ServletResponse response
    ) {
        sendUnauthorized(response);
        return false;
    }

    @Override
    protected AuthenticationToken createToken(ServletRequest request, ServletResponse response) {
        HttpServletRequest httpReq = WebUtils.toHttp(request);
        String authz = httpReq.getHeader("Authorization");

        if (allowJwt && authz != null && authz.regionMatches(true, 0, "Bearer ", 0, 7)) {
            String jwt = authz.substring(7).trim();
            return jwt.isEmpty() ? null : new BearerToken(jwt, request.getRemoteHost());
        }

        if (allowBasic && authz != null && authz.regionMatches(true, 0, "Basic ", 0, 6)) {
            return parseBasicToken(authz.substring(6).trim(), request.getRemoteHost());
        }

        if (allowProxyHeaders) {
            return parseProxyHeaderToken(httpReq);
        }

        return null;
    }

    private static AuthenticationToken parseBasicToken(String encoded, String host) {
        try {
            String decoded = new String(Base64.getDecoder().decode(encoded), StandardCharsets.UTF_8);
            int sep = decoded.indexOf(':');
            if (sep <= 0) {
                return null;
            }
            return new UsernamePasswordToken(decoded.substring(0, sep), decoded.substring(sep + 1), false, host);
        } catch (IllegalArgumentException exc) {
            return null;
        }
    }

    private AuthenticationToken parseProxyHeaderToken(HttpServletRequest req) {
        if (!verifyProxyTrust(req)) {
            throw new AuthenticationException("Untrusted proxy identity headers rejected");
        }

        // 1. Azure App Service / Container Apps EasyAuth (X-MS-CLIENT-PRINCIPAL base64 JSON).
        String easyAuth = req.getHeader(easyAuthHeader);
        if (easyAuth != null && !easyAuth.isBlank()) {
            return parseEasyAuthPrincipal(easyAuth.trim());
        }

        // 2. Standard reverse-proxy / oauth2-proxy headers (X-Forwarded-User + X-Forwarded-Groups).
        String user = req.getHeader(userHeader);
        if (user == null || user.isBlank()) {
            return null;
        }
        String rawGroups = req.getHeader(groupsHeader);
        return new ProxyHeaderToken(user.trim(), RoleMapper.parseCsv(rawGroups));
    }

    private boolean verifyProxyTrust(HttpServletRequest req) {
        String expectedSecret = resolveSharedSecret();
        boolean hasSecret = !expectedSecret.isEmpty();

        if (!requireClientCert && !hasSecret && !allowUnauthenticatedProxyHeaders) {
            // Fail closed if no trust mechanism was explicitly configured.
            return false;
        }
        if (requireClientCert) {
            Object attr = req.getAttribute("jakarta.servlet.request.X509Certificate");
            if (!(attr instanceof X509Certificate[] certs) || certs.length == 0) {
                return false;
            }
        }
        if (hasSecret) {
            String presented = req.getHeader(sharedSecretHeader);
            if (presented == null) {
                return false;
            }
            if (!MessageDigest.isEqual(
                expectedSecret.getBytes(StandardCharsets.UTF_8),
                presented.getBytes(StandardCharsets.UTF_8)
            )) {
                return false;
            }
        }
        return true;
    }

    private String resolveSharedSecret() {
        if (!sharedSecretFile.isEmpty()) {
            try {
                return Files.readString(Path.of(sharedSecretFile), StandardCharsets.UTF_8).trim();
            } catch (Exception exc) {
                return "";
            }
        }
        return sharedSecret;
    }

    private AuthenticationToken parseEasyAuthPrincipal(String b64Json) {
        try {
            String json = new String(Base64.getDecoder().decode(b64Json), StandardCharsets.UTF_8);
            JsonObject obj = JsonParser.parseString(json).getAsJsonObject();
            String user = obj.has("userDetails") && obj.get("userDetails").isJsonPrimitive()
                ? obj.get("userDetails").getAsString()
                : (obj.has("userId") && obj.get("userId").isJsonPrimitive() ? obj.get("userId").getAsString() : "");
            if (user.isBlank()) {
                return null;
            }
            Set<String> groups = new LinkedHashSet<>();
            if (obj.has("userRoles") && obj.get("userRoles").isJsonArray()) {
                for (JsonElement el : obj.getAsJsonArray("userRoles")) {
                    if (el.isJsonPrimitive()) {
                        groups.add(el.getAsString().trim());
                    }
                }
            }
            if (obj.has("claims") && obj.get("claims").isJsonArray()) {
                JsonArray claims = obj.getAsJsonArray("claims");
                for (JsonElement el : claims) {
                    if (!el.isJsonObject()) {
                        continue;
                    }
                    JsonObject claim = el.getAsJsonObject();
                    String typ = claim.has("typ") && claim.get("typ").isJsonPrimitive()
                        ? claim.get("typ").getAsString()
                        : "";
                    String val = claim.has("val") && claim.get("val").isJsonPrimitive()
                        ? claim.get("val").getAsString().trim()
                        : "";
                    if (!val.isEmpty() && (easyAuthGroupsClaim.equals(typ) || "groups".equals(typ) || "roles".equals(typ))) {
                        groups.add(val);
                    }
                }
            }
            return new ProxyHeaderToken(user.trim(), groups);
        } catch (Exception exc) {
            return null;
        }
    }

    private void sendUnauthorized(ServletResponse response) {
        HttpServletResponse httpResp = WebUtils.toHttp(response);
        httpResp.setStatus(HttpServletResponse.SC_UNAUTHORIZED);
        if (allowJwt) {
            httpResp.setHeader("WWW-Authenticate", "Bearer realm=\"pgfuseki\"");
        } else if (allowBasic) {
            httpResp.setHeader("WWW-Authenticate", "Basic realm=\"pgfuseki\"");
        }
    }
}
