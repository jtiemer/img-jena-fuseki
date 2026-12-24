package io.github.jtiemer.pgfuseki.shiro;

import io.github.jtiemer.pgfuseki.config.AssemblerStagingTool;
import com.sun.net.httpserver.HttpServer;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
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
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import org.apache.shiro.authc.AuthenticationException;
import org.apache.shiro.authc.AuthenticationInfo;
import org.apache.shiro.authc.AuthenticationToken;
import org.apache.shiro.authc.BearerToken;
import org.apache.shiro.authc.UsernamePasswordToken;
import org.apache.shiro.authz.AuthorizationInfo;
import org.apache.shiro.authz.ModularRealmAuthorizer;
import org.apache.shiro.authz.SimpleAuthorizationInfo;
import org.apache.shiro.config.Ini;
import org.apache.shiro.subject.PrincipalCollection;
import org.apache.shiro.subject.SimplePrincipalCollection;

/**
 * Self-contained JDK unit tests for pgfuseki's Apache Shiro 2.2.1 enterprise auth plugin (#184, Wave 1).
 * Runs with zero external test dependencies beyond JDK + Fuseki's bundled fuseki-server.jar.
 */
public final class ShiroAuthUnitTest {
    private static final Base64.Encoder B64URL = Base64.getUrlEncoder().withoutPadding();

    public static void main(String[] args) throws Exception {
        int passed = 0;
        List<NamedTest> tests = List.of(
            new NamedTest("roleMapperCsvAndRolePermissions", ShiroAuthUnitTest::testRoleMapperCsvAndRolePermissions),
            new NamedTest("proxyHeaderRealmAuthAndAuthz", ShiroAuthUnitTest::testProxyHeaderRealmAuthAndAuthz),
            new NamedTest("isolatedIniRealmBlocksHybridPrivilegeInheritance", ShiroAuthUnitTest::testIsolatedIniRealmBlocksHybridPrivilegeInheritance),
            new NamedTest("jwtRealmRs256AndEs256HappyPaths", ShiroAuthUnitTest::testJwtRealmRs256AndEs256HappyPaths),
            new NamedTest("jwtRealmRemoteHttpJwksAndAdversarial", ShiroAuthUnitTest::testJwtRealmRemoteHttpJwksAndAdversarial),
            new NamedTest("jwtRealmSingleFlightConcurrencyAndBackoff", ShiroAuthUnitTest::testJwtRealmSingleFlightConcurrencyAndBackoff),
            new NamedTest("jwtRealmSchemeSizeAndJwkUseValidation", ShiroAuthUnitTest::testJwtRealmSchemeSizeAndJwkUseValidation),
            new NamedTest("jwtRealmCognitoAccessAndIdTokenProfiles", ShiroAuthUnitTest::testJwtRealmCognitoAccessAndIdTokenProfiles),
            new NamedTest("enterpriseAuthFilterJwtAndBasicDispatch", ShiroAuthUnitTest::testEnterpriseAuthFilterJwtAndBasicDispatch),
            new NamedTest("enterpriseAuthFilterProxyTrustAndEasyAuth", ShiroAuthUnitTest::testEnterpriseAuthFilterProxyTrustAndEasyAuth),
            new NamedTest("enterpriseAuthFilterFailClosedOnBrokenSecretFile", ShiroAuthUnitTest::testEnterpriseAuthFilterFailClosedOnBrokenSecretFile),
            new NamedTest("enterpriseAuthFilterStatelessUnauthorized", ShiroAuthUnitTest::testEnterpriseAuthFilterStatelessUnauthorized),
            new NamedTest("assemblerStagingToolStructuralResolution", ShiroAuthUnitTest::testAssemblerStagingToolStructuralResolution)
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

    private static final class MutableClock extends Clock {
        private final AtomicLong epochSec;

        MutableClock(long initialEpochSec) {
            this.epochSec = new AtomicLong(initialEpochSec);
        }

        void advanceSeconds(long delta) {
            epochSec.addAndGet(delta);
        }

        @Override
        public ZoneOffset getZone() {
            return ZoneOffset.UTC;
        }

        @Override
        public Clock withZone(java.time.ZoneId zone) {
            return this;
        }

        @Override
        public Instant instant() {
            return Instant.ofEpochSecond(epochSec.get());
        }
    }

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
        realm.setName("proxyRealm");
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

    /** F01 (#167): Verify hybrid ModularRealmAuthorizer never leaks local IniRealm roles to external subjects. */
    private static void testIsolatedIniRealmBlocksHybridPrivilegeInheritance() throws Exception {
        Ini ini = new Ini();
        ini.load("[users]\nadmin = secret, admin\nrw_user = secret, write\n[roles]\nadmin = *\nwrite = sparql:query, sparql:update\n");

        IsolatedIniRealm pwRealm = new IsolatedIniRealm();
        pwRealm.setName("pwRealm");
        pwRealm.setIni(ini);
        pwRealm.init();

        KeyPairGenerator rsaGen = KeyPairGenerator.getInstance("RSA");
        rsaGen.initialize(2048);
        KeyPair rsaKp = rsaGen.generateKeyPair();
        Path jwksFile = Files.createTempFile("pgfuseki-f01-jwks-", ".json");
        try {
            Files.writeString(
                jwksFile,
                "{\"keys\":[" + rsaJwkJson((RSAPublicKey) rsaKp.getPublic(), "k1") + "]}",
                StandardCharsets.UTF_8
            );
            JwtAuthorizingRealm jwtRealm = new JwtAuthorizingRealm();
            jwtRealm.setName("jwtRealm");
            jwtRealm.setJwksUrl(jwksFile.toUri().toString());
            jwtRealm.setIssuer("https://idp.example.test");
            jwtRealm.setAudience("api://pgfuseki");
            jwtRealm.setReadGroups("Fuseki.Read");

            ProxyHeaderRealm proxyRealm = new ProxyHeaderRealm();
            proxyRealm.setName("proxyRealm");
            proxyRealm.setReadGroups("Fuseki.Read");

            // 1. jwt+basic collision: external JWT with sub="admin" and no mapped roles.
            ModularRealmAuthorizer jwtHybrid = new ModularRealmAuthorizer(List.of(jwtRealm, pwRealm));
            long exp = Instant.now().getEpochSecond() + 300;
            String collidingNoRolesJwt = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"admin\","
                    + "\"roles\":[],\"exp\":" + exp + "}"
            );
            PrincipalCollection jwtAdminNoRoles = jwtRealm.doGetAuthenticationInfo(new BearerToken(collidingNoRolesJwt))
                .getPrincipals();
            assertTrue(!jwtHybrid.hasRole(jwtAdminNoRoles, "admin"), "external JWT sub=admin must NOT inherit local admin role");
            assertTrue(!jwtHybrid.isPermitted(jwtAdminNoRoles, "sparql:query"), "external JWT sub=admin with no roles denied");

            // External JWT with sub="admin" and only Fuseki.Read gets read perms ONLY.
            String collidingReadJwt = signJwt(
                "RS256",
                "k1",
                rsaKp.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"admin\","
                    + "\"roles\":[\"Fuseki.Read\"],\"exp\":" + exp + "}"
            );
            PrincipalCollection jwtAdminReadOnly = jwtRealm.doGetAuthenticationInfo(new BearerToken(collidingReadJwt))
                .getPrincipals();
            assertTrue(jwtHybrid.isPermitted(jwtAdminReadOnly, "sparql:query"), "external JWT sub=admin with Read allowed query");
            assertTrue(!jwtHybrid.hasRole(jwtAdminReadOnly, "admin"), "external JWT sub=admin with Read must NOT get admin role");
            assertTrue(!jwtHybrid.isPermitted(jwtAdminReadOnly, "sparql:update"), "external JWT sub=admin with Read denied update");

            // 2. proxy-header+basic collision: proxy user "admin" with no mapped roles.
            ModularRealmAuthorizer proxyHybrid = new ModularRealmAuthorizer(List.of(proxyRealm, pwRealm));
            PrincipalCollection proxyAdminNoRoles = proxyRealm
                .doGetAuthenticationInfo(new ProxyHeaderToken("admin", Set.of("Unmapped")))
                .getPrincipals();
            assertTrue(!proxyHybrid.hasRole(proxyAdminNoRoles, "admin"), "proxy user admin must NOT inherit local admin role");
            assertTrue(!proxyHybrid.isPermitted(proxyAdminNoRoles, "sparql:query"), "proxy user admin unmapped denied");

            // 3. Genuine local Basic Auth login authenticated by pwRealm STILL receives local admin role.
            AuthenticationInfo localAuth = pwRealm.getAuthenticationInfo(new UsernamePasswordToken("admin", "secret"));
            assertTrue(jwtHybrid.hasRole(localAuth.getPrincipals(), "admin"), "local pwRealm admin retains admin role");
            assertTrue(jwtHybrid.isPermitted(localAuth.getPrincipals(), "sparql:update"), "local pwRealm admin retains wildcard perms");
            assertTrue(proxyHybrid.hasRole(localAuth.getPrincipals(), "admin"), "local pwRealm admin retains role in proxy hybrid");
        } finally {
            Files.deleteIfExists(jwksFile);
        }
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
            realm.setName("jwtRealm");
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
            realm.setAllowInsecureHttpJwks(true);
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

    /** F08 (#169): Single-flight concurrent JWKS refresh, outage backoff, unknown-kid throttle, and key rotation. */
    private static void testJwtRealmSingleFlightConcurrencyAndBackoff() throws Exception {
        KeyPairGenerator rsaGen = KeyPairGenerator.getInstance("RSA");
        rsaGen.initialize(2048);
        KeyPair kp1 = rsaGen.generateKeyPair();
        KeyPair kp2 = rsaGen.generateKeyPair();

        String jwks1 = "{\"keys\":[" + rsaJwkJson((RSAPublicKey) kp1.getPublic(), "k1") + "]}";
        String jwks2 = "{\"keys\":[" + rsaJwkJson((RSAPublicKey) kp2.getPublic(), "k2") + "]}";

        AtomicInteger hits = new AtomicInteger(0);
        AtomicInteger status = new AtomicInteger(200);
        AtomicReference<String> bodyRef = new AtomicReference<>(jwks1);

        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/jwks.json", exchange -> {
            hits.incrementAndGet();
            try {
                Thread.sleep(50);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
            int code = status.get();
            byte[] body = code == 200 ? bodyRef.get().getBytes(StandardCharsets.UTF_8) : "err".getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(code, body.length);
            try (OutputStream os = exchange.getResponseBody()) {
                os.write(body);
            }
        });
        server.start();
        ExecutorService pool = Executors.newFixedThreadPool(12);
        try {
            MutableClock clock = new MutableClock(1_800_000_000L);
            JwtAuthorizingRealm realm = new JwtAuthorizingRealm();
            realm.setClock(clock);
            realm.setJwksUrl("http://127.0.0.1:" + server.getAddress().getPort() + "/jwks.json");
            realm.setAllowInsecureHttpJwks(true);
            realm.setIssuer("https://idp.example.test");
            realm.setAudience("api://pgfuseki");
            realm.setJwksCacheTtlSeconds(60);
            realm.setJwksFailureBackoffSeconds(15);

            String jwt1 = signJwt(
                "RS256",
                "k1",
                kp1.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"u1\",\"exp\":1800003600}"
            );

            // 1. 12 concurrent callers on cold cache -> EXACTLY 1 HTTP request!
            CountDownLatch startCold = new CountDownLatch(1);
            List<Future<AuthenticationInfo>> coldFutures = new ArrayList<>();
            for (int i = 0; i < 12; i++) {
                coldFutures.add(pool.submit(() -> {
                    startCold.await();
                    return realm.doGetAuthenticationInfo(new BearerToken(jwt1));
                }));
            }
            startCold.countDown();
            for (Future<AuthenticationInfo> f : coldFutures) {
                assertEquals("u1", f.get().getPrincipals().oneByType(AuthenticatedPrincipal.class).getSubject(), "cold auth ok");
            }
            assertEquals(1, hits.get(), "cold concurrent requests must coalesce to 1 JWKS fetch");

            // 2. Concurrent callers hitting expired cache -> EXACTLY 1 additional HTTP request!
            clock.advanceSeconds(65);
            CountDownLatch startExp = new CountDownLatch(1);
            List<Future<AuthenticationInfo>> expFutures = new ArrayList<>();
            for (int i = 0; i < 12; i++) {
                expFutures.add(pool.submit(() -> {
                    startExp.await();
                    return realm.doGetAuthenticationInfo(new BearerToken(jwt1));
                }));
            }
            startExp.countDown();
            for (Future<AuthenticationInfo> f : expFutures) {
                f.get();
            }
            assertEquals(2, hits.get(), "expired concurrent requests must coalesce to 1 JWKS fetch");

            // 3. Unknown-kid flood immediately after refresh is throttled (0 extra hits within 5s cooldown).
            String unknownKidJwt = signJwt(
                "RS256",
                "unknown-kid",
                kp2.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"u2\",\"exp\":1800003600}"
            );
            for (int i = 0; i < 5; i++) {
                assertThrows(
                    AuthenticationException.class,
                    () -> realm.doGetAuthenticationInfo(new BearerToken(unknownKidJwt)),
                    "unknown kid rejected"
                );
            }
            assertEquals(2, hits.get(), "unknown-kid flood within 5s cooldown must not hit JWKS");

            // 4. Key rotation after 5s cooldown picks up k2 cleanly in 1 fetch.
            bodyRef.set(jwks2);
            clock.advanceSeconds(6);
            String jwt2 = signJwt(
                "RS256",
                "k2",
                kp2.getPrivate(),
                "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"u2\",\"exp\":1800003600}"
            );
            AuthenticationInfo rotated = realm.doGetAuthenticationInfo(new BearerToken(jwt2));
            assertEquals("u2", rotated.getPrincipals().oneByType(AuthenticatedPrincipal.class).getSubject(), "rotated key accepted");
            assertEquals(3, hits.get(), "key rotation fetched JWKS once");

            // 5. Outage backoff on empty-cache realm: HTTP 500 triggers 1 hit, subsequent callers throttled, then recovers.
            JwtAuthorizingRealm outageRealm = new JwtAuthorizingRealm();
            outageRealm.setClock(clock);
            outageRealm.setJwksUrl("http://127.0.0.1:" + server.getAddress().getPort() + "/jwks.json");
            outageRealm.setAllowInsecureHttpJwks(true);
            outageRealm.setIssuer("https://idp.example.test");
            outageRealm.setAudience("api://pgfuseki");
            outageRealm.setJwksFailureBackoffSeconds(15);

            status.set(500);
            int hitsBeforeOutage = hits.get();
            for (int i = 0; i < 5; i++) {
                assertThrows(
                    AuthenticationException.class,
                    () -> outageRealm.doGetAuthenticationInfo(new BearerToken(jwt2)),
                    "outage rejects token"
                );
            }
            assertEquals(hitsBeforeOutage + 1, hits.get(), "outage backoff must bound retries to 1 fetch");

            // Empty keyset also fails closed and triggers backoff.
            status.set(200);
            bodyRef.set("{\"keys\":[]}");
            clock.advanceSeconds(16);
            assertThrows(
                AuthenticationException.class,
                () -> outageRealm.doGetAuthenticationInfo(new BearerToken(jwt2)),
                "empty JWKS fails closed"
            );
            int hitsAfterEmpty = hits.get();
            assertThrows(
                AuthenticationException.class,
                () -> outageRealm.doGetAuthenticationInfo(new BearerToken(jwt2)),
                "empty JWKS backoff throttles immediate retry"
            );
            assertEquals(hitsAfterEmpty, hits.get(), "backoff throttled retry after empty JWKS");

            // Recovery once server returns valid JWKS and backoff elapses.
            bodyRef.set(jwks2);
            clock.advanceSeconds(16);
            AuthenticationInfo recovered = outageRealm.doGetAuthenticationInfo(new BearerToken(jwt2));
            assertEquals("u2", recovered.getPrincipals().oneByType(AuthenticatedPrincipal.class).getSubject(), "recovered after outage");
        } finally {
            pool.shutdownNow();
            server.stop(0);
        }
    }

    /** F08 (#169): Enforce HTTPS/file scheme allowlist, response size cap, and JWK use/alg validation. */
    private static void testJwtRealmSchemeSizeAndJwkUseValidation() throws Exception {
        KeyPairGenerator rsaGen = KeyPairGenerator.getInstance("RSA");
        rsaGen.initialize(2048);
        KeyPair rsaKp = rsaGen.generateKeyPair();
        long exp = Instant.now().getEpochSecond() + 300;
        String jwt = signJwt(
            "RS256",
            "k1",
            rsaKp.getPrivate(),
            "{\"iss\":\"https://idp.example.test\",\"aud\":\"api://pgfuseki\",\"sub\":\"alice\",\"exp\":" + exp + "}"
        );

        // 1. Plain http:// rejected by default.
        JwtAuthorizingRealm strictRealm = new JwtAuthorizingRealm();
        strictRealm.setJwksUrl("http://127.0.0.1:9/jwks.json");
        strictRealm.setIssuer("https://idp.example.test");
        strictRealm.setAudience("api://pgfuseki");
        assertThrows(
            AuthenticationException.class,
            () -> strictRealm.doGetAuthenticationInfo(new BearerToken(jwt)),
            "insecure http:// JWKS must be rejected by default"
        );

        // 2. JWK with use="enc" must NOT be accepted for signature verification.
        Path encKeyFile = Files.createTempFile("pgfuseki-enc-jwk-", ".json");
        Path bigFile = Files.createTempFile("pgfuseki-big-jwks-", ".json");
        try {
            String encJwk = rsaJwkJson((RSAPublicKey) rsaKp.getPublic(), "k1").replace("\"use\":\"sig\"", "\"use\":\"enc\"");
            Files.writeString(encKeyFile, "{\"keys\":[" + encJwk + "]}", StandardCharsets.UTF_8);

            JwtAuthorizingRealm encRealm = new JwtAuthorizingRealm();
            encRealm.setJwksUrl(encKeyFile.toUri().toString());
            encRealm.setIssuer("https://idp.example.test");
            encRealm.setAudience("api://pgfuseki");
            assertThrows(
                AuthenticationException.class,
                () -> encRealm.doGetAuthenticationInfo(new BearerToken(jwt)),
                "JWK with use=enc must be rejected for signature verification"
            );

            // 3. Oversized JWKS file (>1 MiB) rejected before parsing.
            Files.write(bigFile, new byte[1_048_577]);
            JwtAuthorizingRealm bigRealm = new JwtAuthorizingRealm();
            bigRealm.setJwksUrl(bigFile.toUri().toString());
            bigRealm.setIssuer("https://idp.example.test");
            bigRealm.setAudience("api://pgfuseki");
            assertThrows(
                AuthenticationException.class,
                () -> bigRealm.doGetAuthenticationInfo(new BearerToken(jwt)),
                "oversized JWKS must be rejected"
            );
        } finally {
            Files.deleteIfExists(encKeyFile);
            Files.deleteIfExists(bigFile);
        }
    }

    /** F13 (#170): Explicit AWS Cognito access-token (client_id + token_use=access) and ID-token validation. */
    private static void testJwtRealmCognitoAccessAndIdTokenProfiles() throws Exception {
        KeyPairGenerator rsaGen = KeyPairGenerator.getInstance("RSA");
        rsaGen.initialize(2048);
        KeyPair rsaKp = rsaGen.generateKeyPair();
        Path jwksFile = Files.createTempFile("pgfuseki-cognito-jwks-", ".json");
        try {
            Files.writeString(
                jwksFile,
                "{\"keys\":[" + rsaJwkJson((RSAPublicKey) rsaKp.getPublic(), "cog-1") + "]}",
                StandardCharsets.UTF_8
            );
            long exp = Instant.now().getEpochSecond() + 300;
            String issuer = "https://cognito-idp.eu-central-1.amazonaws.com/eu-central-1_TestPool";

            String accessJwt = signJwt(
                "RS256",
                "cog-1",
                rsaKp.getPrivate(),
                "{\"iss\":\"" + issuer + "\",\"client_id\":\"app-client-123\",\"token_use\":\"access\","
                    + "\"sub\":\"user-uuid-1\",\"cognito:groups\":[\"fuseki-writers\"],\"exp\":" + exp + "}"
            );
            String idJwt = signJwt(
                "RS256",
                "cog-1",
                rsaKp.getPrivate(),
                "{\"iss\":\"" + issuer + "\",\"aud\":\"app-client-123\",\"token_use\":\"id\","
                    + "\"sub\":\"user-uuid-1\",\"cognito:groups\":[\"fuseki-writers\"],\"exp\":" + exp + "}"
            );
            String wrongClientAccessJwt = signJwt(
                "RS256",
                "cog-1",
                rsaKp.getPrivate(),
                "{\"iss\":\"" + issuer + "\",\"client_id\":\"other-client\",\"token_use\":\"access\","
                    + "\"sub\":\"user-uuid-1\",\"cognito:groups\":[\"fuseki-writers\"],\"exp\":" + exp + "}"
            );

            // 1. Generic default config (audienceClaim="aud") must NOT silently accept Cognito access tokens without aud.
            JwtAuthorizingRealm genericRealm = new JwtAuthorizingRealm();
            genericRealm.setJwksUrl(jwksFile.toUri().toString());
            genericRealm.setIssuer(issuer);
            genericRealm.setAudience("app-client-123");
            assertThrows(
                AuthenticationException.class,
                () -> genericRealm.doGetAuthenticationInfo(new BearerToken(accessJwt)),
                "generic aud validation must not unconditionally fall back to client_id"
            );

            // 2. Explicit Cognito access-token profile accepts valid access token and rejects ID token & wrong client_id.
            JwtAuthorizingRealm cognitoAccessRealm = new JwtAuthorizingRealm();
            cognitoAccessRealm.setName("jwtRealm");
            cognitoAccessRealm.setJwksUrl(jwksFile.toUri().toString());
            cognitoAccessRealm.setIssuer(issuer);
            cognitoAccessRealm.setAudience("app-client-123");
            cognitoAccessRealm.setAudienceClaim("client_id");
            cognitoAccessRealm.setRequiredTokenUse("access");
            cognitoAccessRealm.setGroupsClaim("cognito:groups");
            cognitoAccessRealm.setWriteGroups("fuseki-writers");

            AuthenticationInfo info = cognitoAccessRealm.doGetAuthenticationInfo(new BearerToken(accessJwt));
            AuthorizationInfo authz = cognitoAccessRealm.doGetAuthorizationInfo(info.getPrincipals());
            assertEquals("user-uuid-1", info.getPrincipals().oneByType(AuthenticatedPrincipal.class).getSubject(), "Cognito sub");
            assertEquals(Set.of("write"), authz.getRoles(), "Cognito cognito:groups mapped to write");

            assertThrows(
                AuthenticationException.class,
                () -> cognitoAccessRealm.doGetAuthenticationInfo(new BearerToken(idJwt)),
                "access-token profile must reject Cognito ID token"
            );
            assertThrows(
                AuthenticationException.class,
                () -> cognitoAccessRealm.doGetAuthenticationInfo(new BearerToken(wrongClientAccessJwt)),
                "wrong client_id must be rejected"
            );
        } finally {
            Files.deleteIfExists(jwksFile);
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

        // 2. Shared secret file + mTLS certificate conjunction + Azure App Service claims-only EasyAuth (#170).
        Path secretFile = Files.createTempFile("pgfuseki-proxy-secret-", ".txt");
        try {
            Files.writeString(secretFile, "top-secret-token\n", StandardCharsets.UTF_8);
            EnterpriseAuthFilter filter = new EnterpriseAuthFilter();
            filter.setAllowProxyHeaders(true);
            filter.setRequireClientCert(true);
            filter.setSharedSecretFile(secretFile.toString());

            HttpServletRequest noCertReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "top-secret-token", "X-Forwarded-User", "alice", "X-Forwarded-Groups", "Read"),
                Map.of()
            );
            assertThrows(
                AuthenticationException.class,
                () -> filter.createToken(noCertReq, mockResponse(new int[1], new HashMap<>())),
                "missing client cert must fail"
            );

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

            // F13 (#170): Real Azure App Service / Container Apps EasyAuth (claims-only, NO top-level userDetails!).
            String appServiceEasyAuth = Base64.getEncoder().encodeToString(
                ("{\"auth_typ\":\"aad\","
                    + "\"name_typ\":\"http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name\","
                    + "\"role_typ\":\"http://schemas.microsoft.com/ws/2008/06/identity/claims/role\","
                    + "\"claims\":["
                    + "{\"typ\":\"http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name\",\"val\":\"alice@corp.example\"},"
                    + "{\"typ\":\"http://schemas.microsoft.com/ws/2008/06/identity/claims/role\",\"val\":\"Fuseki.Admin\"}"
                    + "]}")
                    .getBytes(StandardCharsets.UTF_8)
            );
            HttpServletRequest easyReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "top-secret-token", "X-MS-CLIENT-PRINCIPAL", appServiceEasyAuth),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            AuthenticationToken easyTok = filter.createToken(easyReq, mockResponse(new int[1], new HashMap<>()));
            assertTrue(easyTok instanceof ProxyHeaderToken, "App Service EasyAuth returns ProxyHeaderToken");
            assertEquals("alice@corp.example", ((ProxyHeaderToken) easyTok).getSubject(), "App Service EasyAuth subject");
            assertEquals(Set.of("Fuseki.Admin"), ((ProxyHeaderToken) easyTok).getGroups(), "App Service EasyAuth roles");

            // Legacy Static Web Apps schema (top-level userDetails) still supported.
            String swaEasyAuth = Base64.getEncoder().encodeToString(
                ("{\"identityProvider\":\"aad\",\"userDetails\":\"bob@corp.example\",\"userRoles\":[\"Fuseki.Read\"]}")
                    .getBytes(StandardCharsets.UTF_8)
            );
            HttpServletRequest swaReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "top-secret-token", "X-MS-CLIENT-PRINCIPAL", swaEasyAuth),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            AuthenticationToken swaTok = filter.createToken(swaReq, mockResponse(new int[1], new HashMap<>()));
            assertEquals("bob@corp.example", ((ProxyHeaderToken) swaTok).getSubject(), "SWA EasyAuth subject");
            assertEquals(Set.of("Fuseki.Read"), ((ProxyHeaderToken) swaTok).getGroups(), "SWA EasyAuth roles");

            // EasyAuth missing any identity claim returns null (fail closed).
            String noUserEasyAuth = Base64.getEncoder().encodeToString(
                "{\"auth_typ\":\"aad\",\"claims\":[{\"typ\":\"roles\",\"val\":\"Fuseki.Admin\"}]}"
                    .getBytes(StandardCharsets.UTF_8)
            );
            HttpServletRequest noUserReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "top-secret-token", "X-MS-CLIENT-PRINCIPAL", noUserEasyAuth),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            assertEquals(null, filter.createToken(noUserReq, mockResponse(new int[1], new HashMap<>())), "EasyAuth without identity -> null");
        } finally {
            Files.deleteIfExists(secretFile);
        }
    }

    /** F14 (#171): Unreadable, empty, or deleted sharedSecretFile must fail closed even when mTLS is active. */
    private static void testEnterpriseAuthFilterFailClosedOnBrokenSecretFile() throws Exception {
        Path secretFile = Files.createTempFile("pgfuseki-f14-secret-", ".txt");
        try {
            Files.writeString(secretFile, "v1-secret\n", StandardCharsets.UTF_8);
            X509Certificate[] fakeCerts = new X509Certificate[] { mockCert() };

            EnterpriseAuthFilter filter = new EnterpriseAuthFilter();
            filter.setAllowProxyHeaders(true);
            filter.setRequireClientCert(true);
            filter.setSharedSecretFile(secretFile.toString());

            // 1. Rotation works atomically: update file -> old secret fails, new secret succeeds.
            Files.writeString(secretFile, "v2-secret\n", StandardCharsets.UTF_8);
            HttpServletRequest oldReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "v1-secret", "X-Forwarded-User", "alice", "X-Forwarded-Groups", "Read"),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            assertThrows(
                AuthenticationException.class,
                () -> filter.createToken(oldReq, mockResponse(new int[1], new HashMap<>())),
                "old rotated secret must fail"
            );
            HttpServletRequest newReq = mockRequest(
                Map.of("X-Proxy-Auth-Secret", "v2-secret", "X-Forwarded-User", "alice", "X-Forwarded-Groups", "Read"),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            assertTrue(filter.createToken(newReq, mockResponse(new int[1], new HashMap<>())) instanceof ProxyHeaderToken, "new rotated secret works");

            // 2. Empty file -> MUST fail closed even with valid mTLS cert (no silent downgrade!).
            Files.writeString(secretFile, "   \n", StandardCharsets.UTF_8);
            HttpServletRequest noSecretReq = mockRequest(
                Map.of("X-Forwarded-User", "alice", "X-Forwarded-Groups", "Fuseki.Admin"),
                Map.of("jakarta.servlet.request.X509Certificate", fakeCerts)
            );
            assertThrows(
                AuthenticationException.class,
                () -> filter.createToken(noSecretReq, mockResponse(new int[1], new HashMap<>())),
                "empty secret file must fail closed even with valid mTLS"
            );

            // 3. Deleted/missing file -> MUST fail closed even with valid mTLS cert!
            Files.delete(secretFile);
            assertThrows(
                AuthenticationException.class,
                () -> filter.createToken(noSecretReq, mockResponse(new int[1], new HashMap<>())),
                "missing secret file must fail closed even with valid mTLS"
            );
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

    /** F05 (#177): Structural RDF assembler resolution for multiline, custom prefixes, multi-dataset, and non-Lucene configs. */
    private static void testAssemblerStagingToolStructuralResolution() throws Exception {
        Path tmpDir = Files.createTempDirectory("pgfuseki-asm-test-");
        try {
            // 1. Multiline Turtle + alternate prefixes + full predicate IRIs + multi-dataset isolation!
            Path multiCfg = tmpDir.resolve("multi.ttl");
            Files.writeString(
                multiCfg,
                """
                @prefix f: <http://jena.apache.org/fuseki#> .
                @prefix t: <http://jena.apache.org/2016/tdb#> .
                @prefix txt: <http://jena.apache.org/text#> .
                @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

                <#svc_alpha> a f:Service ;
                    f:name "alpha" ;
                    f:dataset <#alpha_text> .

                <#alpha_text> a txt:TextDataset ;
                    txt:dataset <#alpha_tdb> ;
                    txt:index <#alpha_idx> .

                <#alpha_tdb> a t:DatasetTDB2 ;
                    <http://jena.apache.org/2016/tdb#location>
                        "/fuseki/data/alpha" .

                <#alpha_idx> a txt:TextIndexLucene ;
                    <http://jena.apache.org/text#directory>
                        "/fuseki/data/alpha-lucene" ;
                    txt:entityMap [
                        txt:entityField "uri" ;
                        txt:defaultField "text" ;
                        txt:map ( [ txt:field "text" ; txt:predicate rdfs:label ] )
                    ] .

                <#svc_beta> a f:Service ;
                    f:name "beta" ;
                    f:dataset <#beta_tdb> .

                <#beta_tdb> a t:DatasetTDB2 ;
                    t:location "/fuseki/data/beta" .
                """,
                StandardCharsets.UTF_8
            );

            Path outAlpha = tmpDir.resolve("stage-alpha.ttl");
            AssemblerStagingTool.ResolutionResult resAlpha = AssemblerStagingTool.resolveAndWrite(
                multiCfg,
                "alpha",
                "/fuseki/data/.restore-stage-1/alpha",
                "/fuseki/data/.restore-stage-1/alpha-lucene",
                outAlpha
            );
            assertTrue(resAlpha.hasLucene(), "alpha has Lucene");
            String alphaTtl = Files.readString(outAlpha, StandardCharsets.UTF_8);
            assertTrue(alphaTtl.contains("/fuseki/data/.restore-stage-1/alpha"), "alpha staged TDB path written");
            assertTrue(alphaTtl.contains("/fuseki/data/.restore-stage-1/alpha-lucene"), "alpha staged Lucene path written");
            assertTrue(!alphaTtl.contains("\"/fuseki/data/alpha\""), "old live alpha TDB path removed");
            assertTrue(!alphaTtl.contains("/fuseki/data/beta"), "unrelated beta dataset excluded");

            // 2. Non-Lucene dataset returns hasLucene=false cleanly.
            Path outBeta = tmpDir.resolve("stage-beta.ttl");
            AssemblerStagingTool.ResolutionResult resBeta = AssemblerStagingTool.resolveAndWrite(
                multiCfg,
                "beta",
                "/fuseki/data/.restore-stage-1/beta",
                "/fuseki/data/.restore-stage-1/beta-lucene",
                outBeta
            );
            assertTrue(!resBeta.hasLucene(), "beta has no Lucene");

            // 3. Unknown dataset in multi-dataset config fails closed.
            assertThrows(
                IllegalArgumentException.class,
                () -> AssemblerStagingTool.resolveAndWrite(multiCfg, "missing", "/stage/m", "/stage/m-l", tmpDir.resolve("x.ttl")),
                "missing dataset must fail closed"
            );

            // 4. Ambiguous duplicate service names fail closed.
            Path dupCfg = tmpDir.resolve("dup.ttl");
            Files.writeString(
                dupCfg,
                """
                @prefix fuseki: <http://jena.apache.org/fuseki#> .
                @prefix tdb2: <http://jena.apache.org/2016/tdb#> .
                <#s1> a fuseki:Service ; fuseki:name "dup" ; fuseki:dataset [ a tdb2:DatasetTDB2 ; tdb2:location "/a" ] .
                <#s2> a fuseki:Service ; fuseki:name "dup" ; fuseki:dataset [ a tdb2:DatasetTDB2 ; tdb2:location "/b" ] .
                """,
                StandardCharsets.UTF_8
            );
            assertThrows(
                IllegalArgumentException.class,
                () -> AssemblerStagingTool.resolveAndWrite(dupCfg, "dup", "/s/t", "/s/l", tmpDir.resolve("d.ttl")),
                "ambiguous duplicate services must fail closed"
            );
        } finally {
            try (var stream = Files.walk(tmpDir)) {
                stream.sorted(java.util.Comparator.reverseOrder()).forEach(p -> p.toFile().delete());
            }
        }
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
