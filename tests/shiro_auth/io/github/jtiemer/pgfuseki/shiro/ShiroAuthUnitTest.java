package io.github.jtiemer.pgfuseki.shiro;

import com.sun.net.httpserver.HttpServer;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.io.OutputStream;
import java.lang.reflect.Proxy;
import java.math.BigInteger;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.PrivateKey;
import java.security.Signature;
import java.security.cert.X509Certificate;
import java.security.interfaces.ECPublicKey;
import java.security.interfaces.RSAPublicKey;
import java.security.spec.ECGenParameterSpec;
import java.time.Instant;
import java.util.Base64;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.atomic.AtomicInteger;
import org.apache.shiro.authc.AuthenticationException;
import org.apache.shiro.authc.AuthenticationInfo;
import org.apache.shiro.authc.AuthenticationToken;
import org.apache.shiro.authc.BearerToken;
import org.apache.shiro.authc.UsernamePasswordToken;
import org.apache.shiro.authz.AuthorizationInfo;
import org.apache.shiro.authz.SimpleAuthorizationInfo;
import org.apache.shiro.subject.SimplePrincipalCollection;

/**
 * Self-contained JDK unit tests for pgfuseki's Apache Shiro 2.2.1 enterprise auth plugin (#184).
 * Runs with zero external test dependencies beyond JDK + Fuseki's bundled fuseki-server.jar.
 */
public final class ShiroAuthUnitTest {
    private static final Base64.Encoder B64URL = Base64.getUrlEncoder().withoutPadding();

    public static void main(String[] args) throws Exception {
        int passed = 0;
        List<NamedTest> tests = List.of(
            new NamedTest("roleMapperCsvAndRolePermissions", ShiroAuthUnitTest::testRoleMapperCsvAndRolePermissions),
            new NamedTest("proxyHeaderRealmAuthAndAuthz", ShiroAuthUnitTest::testProxyHeaderRealmAuthAndAuthz),
            new NamedTest("jwtRealmRs256AndEs256HappyPaths", ShiroAuthUnitTest::testJwtRealmRs256AndEs256HappyPaths),
            new NamedTest("jwtRealmRemoteHttpJwksAndAdversarial", ShiroAuthUnitTest::testJwtRealmRemoteHttpJwksAndAdversarial),
            new NamedTest("enterpriseAuthFilterJwtAndBasicDispatch", ShiroAuthUnitTest::testEnterpriseAuthFilterJwtAndBasicDispatch),
            new NamedTest("enterpriseAuthFilterProxyTrustAndEasyAuth", ShiroAuthUnitTest::testEnterpriseAuthFilterProxyTrustAndEasyAuth),
            new NamedTest("enterpriseAuthFilterStatelessUnauthorized", ShiroAuthUnitTest::testEnterpriseAuthFilterStatelessUnauthorized)
        );
        for (NamedTest t : tests) {
            t.body.run();
            passed++;
            System.out.println("[PASS] " + t.name);
        }
        System.out.println("All " + passed + " shiro-auth Java unit tests passed.");
    }

    @FunctionalInterface
    private interface ThrowingRunnable {
        void run() throws Exception;
    }

    private record NamedTest(String name, ThrowingRunnable body) {}

    private static void assertTrue(boolean cond, String msg) {
        if (!cond) {
            throw new AssertionError("Assertion failed: " + msg);
        }
    }

    private static void assertEquals(Object expected, Object actual, String msg) {
        if (expected == null ? actual != null : !expected.equals(actual)) {
            throw new AssertionError(msg + " (expected=" + expected + ", actual=" + actual + ")");
        }
    }

    private static void assertThrows(Class<? extends Throwable> expectedType, ThrowingRunnable body, String msg) {
        try {
            body.run();
        } catch (Throwable t) {
            if (expectedType.isInstance(t)) {
                return;
            }
            throw new AssertionError(msg + " (unexpected exception type: " + t.getClass().getName() + ")", t);
        }
        throw new AssertionError(msg + " (expected " + expectedType.getSimpleName() + " to be thrown)");
    }

    private static void testRoleMapperCsvAndRolePermissions() {
        assertEquals(Set.of("a", "b", "c"), RoleMapper.parseCsv(" a , b ; c ,, "), "parseCsv trims & splits");
        assertTrue(RoleMapper.parseCsv(null).isEmpty(), "null csv is empty");
        assertTrue(RoleMapper.parseCsv("   ").isEmpty(), "blank csv is empty");

        RoleMapper mapper = new RoleMapper();
        mapper.setAdminGroups("Fuseki.Admin");
        mapper.setWriteGroups("Fuseki.Write");
        mapper.setReadGroups("Fuseki.Read");
        mapper.setBackupGroups("Fuseki.Backup");

        SimpleAuthorizationInfo admin = mapper.buildAuthorizationInfo(Set.of("Fuseki.Admin"));
        assertTrue(admin.getRoles().contains("admin"), "admin role granted");
        assertTrue(admin.getStringPermissions().contains("*"), "admin wildcard perm granted");

        SimpleAuthorizationInfo writer = mapper.buildAuthorizationInfo(Set.of("Fuseki.Write"));
        assertEquals(Set.of("write"), writer.getRoles(), "write role only");
        assertEquals(
            Set.of("sparql:query", "sparql:update", "gsp:read", "gsp:write", "shacl:validate"),
            writer.getStringPermissions(),
            "write permissions"
        );

        SimpleAuthorizationInfo reader = mapper.buildAuthorizationInfo(Set.of("Fuseki.Read"));
        assertEquals(Set.of("read"), reader.getRoles(), "read role only");
        assertEquals(
            Set.of("sparql:query", "gsp:read", "shacl:validate"),
            reader.getStringPermissions(),
            "read permissions"
        );

        SimpleAuthorizationInfo backup = mapper.buildAuthorizationInfo(Set.of("Fuseki.Backup"));
        assertEquals(Set.of("backup"), backup.getRoles(), "backup role only");
        assertEquals(Set.of("gsp:read"), backup.getStringPermissions(), "backup gsp:read only");

        SimpleAuthorizationInfo unmapped = mapper.buildAuthorizationInfo(Set.of("Other.Group"));
        assertTrue(unmapped.getRoles() == null || unmapped.getRoles().isEmpty(), "unmapped group has no roles");
        assertTrue(
            unmapped.getStringPermissions() == null || unmapped.getStringPermissions().isEmpty(),
            "unmapped group has no permissions"
        );
    }

    private static void testProxyHeaderRealmAuthAndAuthz() {
        ProxyHeaderRealm realm = new ProxyHeaderRealm();
        realm.setReadGroups("Readers");
        realm.setBackupGroups("Backups");

        assertTrue(realm.supports(new ProxyHeaderToken("alice", Set.of("Readers"))), "supports ProxyHeaderToken");
        assertTrue(!realm.supports(new BearerToken("tok")), "rejects BearerToken");

        AuthenticationInfo info = realm.doGetAuthenticationInfo(new ProxyHeaderToken("alice", Set.of("Readers")));
        AuthenticatedPrincipal principal = info.getPrincipals().oneByType(AuthenticatedPrincipal.class);
        assertEquals("alice", principal.getSubject(), "principal subject");
        assertEquals("alice", principal.toString(), "principal toString");

        AuthorizationInfo authz = realm.doGetAuthorizationInfo(info.getPrincipals());
        assertEquals(Set.of("read"), authz.getRoles(), "mapped read role");
        assertTrue(authz.getStringPermissions().contains("sparql:query"), "read query perm");
        assertTrue(!authz.getStringPermissions().contains("sparql:update"), "no update perm");

        assertThrows(
            AuthenticationException.class,
            () -> realm.doGetAuthenticationInfo(new ProxyHeaderToken("   ", Set.of("Readers"))),
            "blank subject must fail"
        );
    }

    private static void testJwtRealmRs256AndEs256HappyPaths() throws Exception {
        KeyPairGenerator rsaGen = KeyPairGenerator.getInstance("RSA");
        rsaGen.initialize(2048);
        KeyPair rsaKp = rsaGen.generateKeyPair();

        KeyPairGenerator ecGen = KeyPairGenerator.getInstance("EC");
        ecGen.initialize(new ECGenParameterSpec("secp256r1"));
        KeyPair ecKp = ecGen.generateKeyPair();

        Path jwksFile = Files.createTempFile("pgfuseki-jwks-", ".json");
        try {
            String jwksJson = "{\"keys\":[" + rsaJwkJson((RSAPublicKey) rsaKp.getPublic(), "rsa-1") + ","
                + ecJwkJson((ECPublicKey) ecKp.getPublic(), "ec-1") + "]}";
            Files.writeString(jwksFile, jwksJson, StandardCharsets.UTF_8);

            JwtAuthorizingRealm realm = new JwtAuthorizingRealm();
            realm.setJwksUrl(jwksFile.toUri().toString());
            realm.setIssuer("https://idp.example.test");
            realm.setAudience("api://pgfuseki");
            realm.setGroupsClaim("roles");
            realm.setAdminGroups("Fuseki.Admin");
            realm.setWriteGroups("Fuseki.Write");
            realm.setReadGroups("Fuseki.Read");

            long exp = Instant.now().getEpochSecond() + 300;
            String rsJwt = signJwt(
                "RS256",
                "rsa-1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"alice\","
                    + "\"roles\":[\"Fuseki.Write\"],\"exp\":" + exp + "}"
            );
            AuthenticationInfo rsInfo = realm.doGetAuthenticationInfo(new BearerToken(rsJwt));
            AuthorizationInfo rsAuthz = realm.doGetAuthorizationInfo(rsInfo.getPrincipals());
            assertEquals("alice", rsInfo.getPrincipals().oneByType(AuthenticatedPrincipal.class).getSubject(), "RS256 sub");
            assertEquals(Set.of("write"), rsAuthz.getRoles(), "RS256 write role");

            // ES256 with array aud, delimited roles string, and oid fallback when sub is absent.
            String esJwt = signJwt(
                "ES256",
                "ec-1",
                ecKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":[\"other\",\"api://pgfuseki\"],"
                    + "\"oid\":\"oid-bob\",\"roles\":\"Fuseki.Read,Unmapped\",\"exp\":" + exp + "}"
            );
            AuthenticationInfo esInfo = realm.doGetAuthenticationInfo(new BearerToken(esJwt));
            AuthorizationInfo esAuthz = realm.doGetAuthorizationInfo(esInfo.getPrincipals());
            assertEquals("oid-bob", esInfo.getPrincipals().oneByType(AuthenticatedPrincipal.class).getSubject(), "ES256 oid");
            assertEquals(Set.of("read"), esAuthz.getRoles(), "ES256 read role");
        } finally {
            Files.deleteIfExists(jwksFile);
        }
    }

    private static void testJwtRealmRemoteHttpJwksAndAdversarial() throws Exception {
        KeyPairGenerator rsaGen = KeyPairGenerator.getInstance("RSA");
        rsaGen.initialize(2048);
        KeyPair rsaKp = rsaGen.generateKeyPair();
        KeyPair wrongKp = rsaGen.generateKeyPair();

        String jwksJson = "{\"keys\":[" + rsaJwkJson((RSAPublicKey) rsaKp.getPublic(), "k1") + "]}";
        AtomicInteger hits = new AtomicInteger(0);
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/jwks.json", exchange -> {
            hits.incrementAndGet();
            byte[] body = jwksJson.getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(200, body.length);
            try (OutputStream os = exchange.getResponseBody()) {
                os.write(body);
            }
        });
        server.start();
        try {
            JwtAuthorizingRealm realm = new JwtAuthorizingRealm();
            realm.setJwksUrl("http://127.0.0.1:" + server.getAddress().getPort() + "/jwks.json");
            realm.setIssuer("https://idp.example.test");
            realm.setAudience("api://pgfuseki");
            realm.setReadGroups("Fuseki.Read");

            long now = Instant.now().getEpochSecond();
            String valid = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"carol\","
                    + "\"roles\":[\"Fuseki.Read\"],\"exp\":" + (now + 300) + "}"
            );
            realm.doGetAuthenticationInfo(new BearerToken(valid));
            realm.doGetAuthenticationInfo(new BearerToken(valid));
            assertEquals(1, hits.get(), "JWKS cached across subsequent valid requests");

            // Adversarial tokens must all fail authentication.
            String algNone = B64URL.encodeToString("{\"alg\":\"none\"}".getBytes(StandardCharsets.UTF_8)) + "."
                + B64URL.encodeToString(
                    ("{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"x\",\"exp\":"
                        + (now + 300) + "}").getBytes(StandardCharsets.UTF_8)
                ) + ".";
            String wrongSig = signJwt(
                "RS256",
                "k1",
                wrongKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"x\",\"exp\":" + (now + 300) + "}"
            );
            String expired = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"x\",\"exp\":" + (now - 120) + "}"
            );
            String futureNbf = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"x\",\"nbf\":"
                    + (now + 300) + ",\"exp\":" + (now + 600) + "}"
            );
            String wrongIss = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://evil.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"x\",\"exp\":" + (now + 300) + "}"
            );
            String wrongAud = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"wrong-aud\",\"sub\":\"x\",\"exp\":" + (now + 300) + "}"
            );
            String missingExp = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"x\"}"
            );

            for (String bad : List.of("", "not.a.valid.jwt", algNone, wrongSig, expired, futureNbf, wrongIss, wrongAud, missingExp)) {
                assertThrows(
                    AuthenticationException.class,
                    () -> realm.doGetAuthenticationInfo(new BearerToken(bad)),
                    "adversarial JWT must be rejected"
                );
            }
        } finally {
            server.stop(0);
        }
    }

    private static void testEnterpriseAuthFilterJwtAndBasicDispatch() {
        EnterpriseAuthFilter filter = new EnterpriseAuthFilter();
        filter.setAllowJwt(true);
        filter.setAllowBasic(true);

        HttpServletRequest bearerReq = mockRequest(Map.of("Authorization", "Bearer header.payload.sig"), Map.of());
        AuthenticationToken tok1 = filter.createToken(bearerReq, mockResponse(new int[1], new HashMap<>()));
        assertTrue(tok1 instanceof BearerToken, "dispatches BearerToken");
        assertEquals("header.payload.sig", ((BearerToken) tok1).getToken(), "extracts JWT string");

        String basicVal = Base64.getEncoder().encodeToString("backup_user:s3cr3t:colon".getBytes(StandardCharsets.UTF_8));
        HttpServletRequest basicReq = mockRequest(Map.of("Authorization", "Basic " + basicVal), Map.of());
        AuthenticationToken tok2 = filter.createToken(basicReq, mockResponse(new int[1], new HashMap<>()));
        assertTrue(tok2 instanceof UsernamePasswordToken, "dispatches UsernamePasswordToken");
        assertEquals("backup_user", ((UsernamePasswordToken) tok2).getUsername(), "extracts username");
        assertEquals("s3cr3t:colon", new String(((UsernamePasswordToken) tok2).getPassword()), "preserves colons in password");

        // Malformed Basic header returns null (fail closed).
        HttpServletRequest badBasic = mockRequest(Map.of("Authorization", "Basic !!!notbase64!!!"), Map.of());
        assertEquals(null, filter.createToken(badBasic, mockResponse(new int[1], new HashMap<>())), "malformed basic -> null");
    }

    private static void testEnterpriseAuthFilterProxyTrustAndEasyAuth() throws Exception {
        // 1. Fail-closed when allowProxyHeaders=true but no trust mechanism is configured.
        EnterpriseAuthFilter untrusted = new EnterpriseAuthFilter();
        untrusted.setAllowProxyHeaders(true);
        HttpServletRequest spoofedReq = mockRequest(
            Map.of("X-Forwarded-User", "attacker", "X-Forwarded-Groups", "Fuseki.Admin"),
            Map.of()
        );
        assertThrows(
            AuthenticationException.class,
            () -> untrusted.createToken(spoofedReq, mockResponse(new int[1], new HashMap<>())),
            "untrusted proxy headers must fail closed"
        );

        // 2. Shared secret file + mTLS certificate conjunction.
        Path secretFile = Files.createTempFile("pgfuseki-proxy-secret-", ".txt");
        try {
            Files.writeString(secretFile, "top-secret-token\n", StandardCharsets.UTF_8);
            EnterpriseAuthFilter filter = new EnterpriseAuthFilter();
            filter.setAllowProxyHeaders(true);
            filter.setRequireClientCert(true);
            filter.setSharedSecretFile(secretFile.toString());

            // Missing client cert -> rejected even with valid secret.
            HttpServletRequest noCertReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "top-secret-token", "X-Forwarded-User", "alice", "X-Forwarded-Groups", "Read"),
                Map.of()
            );
            assertThrows(
                AuthenticationException.class,
                () -> filter.createToken(noCertReq, mockResponse(new int[1], new HashMap<>())),
                "missing client cert must fail"
            );

            // Wrong secret -> rejected even with client cert.
            X509Certificate[] fakeCerts = new X509Certificate[] { mockCert() };
            HttpServletRequest wrongSecretReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "wrong", "X-Forwarded-User", "alice", "X-Forwarded-Groups", "Read"),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            assertThrows(
                AuthenticationException.class,
                () -> filter.createToken(wrongSecretReq, mockResponse(new int[1], new HashMap<>())),
                "wrong proxy secret must fail"
            );

            // Valid cert + valid secret -> ProxyHeaderToken.
            HttpServletRequest validReq = mockRequest(
                Map.of(
                    "X-Proxy-Auth-Secret", "top-secret-token",
                    "X-Forwarded-User", "carol",
                    "X-Forwarded-Groups", "Fuseki.Read, Fuseki.Backup"
                ),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            AuthenticationToken tok = filter.createToken(validReq, mockResponse(new int[1], new HashMap<>()));
            assertTrue(tok instanceof ProxyHeaderToken, "returns ProxyHeaderToken");
            ProxyHeaderToken pt = (ProxyHeaderToken) tok;
            assertEquals("carol", pt.getSubject(), "proxy user");
            assertEquals(Set.of("Fuseki.Read", "Fuseki.Backup"), pt.getGroups(), "proxy groups");

            // Azure EasyAuth payload parsing.
            String easyAuth = Base64.getEncoder().encodeToString(
                ("{\"auth_typ\":\"aad\",\"userDetails\":\"alice@corp.example\","
                    + "\"claims\":[{\"typ\":\"roles\",\"val\":\"Fuseki.Admin\"}]}")
                    .getBytes(StandardCharsets.UTF_8)
            );
            HttpServletRequest easyReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "top-secret-token", "X-MS-CLIENT-PRINCIPAL", easyAuth),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            AuthenticationToken easyTok = filter.createToken(easyReq, mockResponse(new int[1], new HashMap<>()));
            assertTrue(easyTok instanceof ProxyHeaderToken, "EasyAuth returns ProxyHeaderToken");
            assertEquals("alice@corp.example", ((ProxyHeaderToken) easyTok).getSubject(), "EasyAuth subject");
            assertEquals(Set.of("Fuseki.Admin"), ((ProxyHeaderToken) easyTok).getGroups(), "EasyAuth roles");
        } finally {
            Files.deleteIfExists(secretFile);
        }
    }

    private static void testEnterpriseAuthFilterStatelessUnauthorized() throws Exception {
        EnterpriseAuthFilter filter = new EnterpriseAuthFilter();
        filter.setAllowJwt(true);

        HttpServletRequest emptyReq = mockRequest(Map.of(), Map.of());
        int[] status = new int[1];
        Map<String, String> respHeaders = new HashMap<>();
        HttpServletResponse resp = mockResponse(status, respHeaders);

        assertTrue(!filter.isAccessAllowed(emptyReq, resp, null), "filter must always authenticate per request");
        assertTrue(!filter.onAccessDenied(emptyReq, resp), "missing token denied");
        assertEquals(401, status[0], "401 status set");
        assertEquals("Bearer realm=\"pgfuseki\"", respHeaders.get("WWW-Authenticate"), "Bearer challenge header");
    }

    private static String signJwt(String alg, String kid, PrivateKey key, String payloadJson) throws Exception {
        String headerJson = "{\"alg\":\"" + alg + "\",\"typ\":\"JWT\",\"kid\":\"" + kid + "\"}";
        String signingInput = B64URL.encodeToString(headerJson.getBytes(StandardCharsets.UTF_8)) + "."
            + B64URL.encodeToString(payloadJson.getBytes(StandardCharsets.UTF_8));
        String jcaAlg = "RS256".equals(alg) ? "SHA256withRSA" : "SHA256withECDSAinP1363Format";
        Signature sig = Signature.getInstance(jcaAlg);
        sig.initSign(key);
        sig.update(signingInput.getBytes(StandardCharsets.US_ASCII));
        return signingInput + "." + B64URL.encodeToString(sig.sign());
    }

    private static String rsaJwkJson(RSAPublicKey pub, String kid) {
        return "{\"kty\":\"RSA\",\"kid\":\"" + kid + "\",\"use\":\"sig\",\"alg\":\"RS256\","
            + "\"n\":\"" + B64URL.encodeToString(unsignedBytes(pub.getModulus())) + "\","
            + "\"e\":\"" + B64URL.encodeToString(unsignedBytes(pub.getPublicExponent())) + "\"}";
    }

    private static String ecJwkJson(ECPublicKey pub, String kid) {
        return "{\"kty\":\"EC\",\"crv\":\"P-256\",\"kid\":\"" + kid + "\",\"use\":\"sig\",\"alg\":\"ES256\","
            + "\"x\":\"" + B64URL.encodeToString(fixedWidthUnsigned(pub.getW().getAffineX(), 32)) + "\","
            + "\"y\":\"" + B64URL.encodeToString(fixedWidthUnsigned(pub.getW().getAffineY(), 32)) + "\"}";
    }

    private static byte[] unsignedBytes(BigInteger value) {
        byte[] raw = value.toByteArray();
        if (raw.length > 1 && raw[0] == 0) {
            byte[] trimmed = new byte[raw.length - 1];
            System.arraycopy(raw, 1, trimmed, 0, trimmed.length);
            return trimmed;
        }
        return raw;
    }

    private static byte[] fixedWidthUnsigned(BigInteger value, int width) {
        byte[] raw = unsignedBytes(value);
        if (raw.length == width) {
            return raw;
        }
        byte[] out = new byte[width];
        System.arraycopy(raw, 0, out, width - raw.length, raw.length);
        return out;
    }

    private static HttpServletRequest mockRequest(Map<String, String> headers, Map<String, Object> attrs) {
        Map<String, String> ciHeaders = new HashMap<>();
        for (Map.Entry<String, String> e : headers.entrySet()) {
            ciHeaders.put(e.getKey().toLowerCase(), e.getValue());
        }
        return (HttpServletRequest) Proxy.newProxyInstance(
            HttpServletRequest.class.getClassLoader(),
            new Class<?>[] { HttpServletRequest.class },
            (proxy, method, args) -> switch (method.getName()) {
                case "getHeader" -> ciHeaders.get(((String) args[0]).toLowerCase());
                case "getAttribute" -> attrs.get(args[0]);
                case "getRemoteHost" -> "127.0.0.1";
                case "getHeaderNames" -> Collections.enumeration(headers.keySet());
                default -> null;
            }
        );
    }

    private static HttpServletResponse mockResponse(int[] statusOut, Map<String, String> headersOut) {
        return (HttpServletResponse) Proxy.newProxyInstance(
            HttpServletResponse.class.getClassLoader(),
            new Class<?>[] { HttpServletResponse.class },
            (proxy, method, args) -> switch (method.getName()) {
                case "setStatus" -> {
                    statusOut[0] = (Integer) args[0];
                    yield null;
                }
                case "setHeader" -> {
                    headersOut.put((String) args[0], (String) args[1]);
                    yield null;
                }
                default -> null;
            }
        );
    }

    private static X509Certificate mockCert() {
        return new X509Certificate() {
            @Override public void checkValidity() {}
            @Override public void checkValidity(java.util.Date date) {}
            @Override public int getVersion() { return 3; }
            @Override public BigInteger getSerialNumber() { return BigInteger.ONE; }
            @Override public java.security.Principal getIssuerDN() { return () -> "CN=test-ca"; }
            @Override public java.security.Principal getSubjectDN() { return () -> "CN=caddy-proxy"; }
            @Override public java.util.Date getNotBefore() { return new java.util.Date(0); }
            @Override public java.util.Date getNotAfter() { return new java.util.Date(Long.MAX_VALUE); }
            @Override public byte[] getTBSCertificate() { return new byte[0]; }
            @Override public byte[] getSignature() { return new byte[0]; }
            @Override public String getSigAlgName() { return "SHA256withRSA"; }
            @Override public String getSigAlgOID() { return "1.2.840.113549.1.1.11"; }
            @Override public byte[] getSigAlgParams() { return null; }
            @Override public boolean[] getIssuerUniqueID() { return null; }
            @Override public boolean[] getSubjectUniqueID() { return null; }
            @Override public boolean[] getKeyUsage() { return null; }
            @Override public int getBasicConstraints() { return -1; }
            @Override public byte[] getEncoded() { return new byte[0]; }
            @Override public void verify(java.security.PublicKey key) {}
            @Override public void verify(java.security.PublicKey key, String sigProvider) {}
            @Override public String toString() { return "MockX509Cert"; }
            @Override public java.security.PublicKey getPublicKey() { return null; }
            @Override public boolean hasUnsupportedCriticalExtension() { return false; }
            @Override public Set<String> getCriticalExtensionOIDs() { return Set.of(); }
            @Override public Set<String> getNonCriticalExtensionOIDs() { return Set.of(); }
            @Override public byte[] getExtensionValue(String oid) { return null; }
        };
    }
}
