package io.github.jtiemer.pgfuseki.shiro;

import java.util.Collection;
import org.apache.shiro.authc.AuthenticationException;
import org.apache.shiro.authc.AuthenticationInfo;
import org.apache.shiro.authc.AuthenticationToken;
import org.apache.shiro.authc.SimpleAuthenticationInfo;
import org.apache.shiro.authz.AuthorizationInfo;
import org.apache.shiro.realm.AuthorizingRealm;
import org.apache.shiro.subject.PrincipalCollection;

/**
 * Stateless Apache Shiro 2.2.1 AuthorizingRealm for proxy-asserted identity headers
 * (e.g. Azure EasyAuth X-MS-CLIENT-PRINCIPAL or oauth2-proxy X-Forwarded-User/Groups).
 */
public final class ProxyHeaderRealm extends AuthorizingRealm {
    private final RoleMapper roleMapper = new RoleMapper();

    public ProxyHeaderRealm() {
        setAuthenticationTokenClass(ProxyHeaderToken.class);
        setCachingEnabled(false);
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
        return token instanceof ProxyHeaderToken;
    }

    @Override
    protected AuthenticationInfo doGetAuthenticationInfo(AuthenticationToken token) throws AuthenticationException {
        if (!(token instanceof ProxyHeaderToken proxyToken)) {
            return null;
        }
        if (proxyToken.getSubject() == null || proxyToken.getSubject().isBlank()) {
            throw new AuthenticationException("Empty proxy-asserted user identity");
        }
        return new SimpleAuthenticationInfo(proxyToken.getPrincipal(), proxyToken.getCredentials(), getName());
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
}
