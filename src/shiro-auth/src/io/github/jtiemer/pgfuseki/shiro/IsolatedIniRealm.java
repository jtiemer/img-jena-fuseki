package io.github.jtiemer.pgfuseki.shiro;

import java.util.Collection;
import org.apache.shiro.authz.AuthorizationInfo;
import org.apache.shiro.realm.text.IniRealm;
import org.apache.shiro.subject.PrincipalCollection;

/**
 * IniRealm subclass that authorizes ONLY principals authenticated by this realm.
 *
 * <p>Prevents externally authenticated JWT or proxy-header subjects (e.g. a subject named
 * {@code "admin"}) from inheriting local {@code shiro.ini} account privileges via Shiro's
 * {@code ModularRealmAuthorizer} fallback to {@code principals.getPrimaryPrincipal().toString()}.
 */
public final class IsolatedIniRealm extends IniRealm {
    @Override
    protected AuthorizationInfo doGetAuthorizationInfo(PrincipalCollection principals) {
        if (principals == null) {
            return null;
        }
        Collection<?> realmPrincipals = principals.fromRealm(getName());
        if (realmPrincipals == null || realmPrincipals.isEmpty()) {
            return null;
        }
        return super.doGetAuthorizationInfo(principals);
    }
}
