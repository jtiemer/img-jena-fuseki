package io.github.jtiemer.pgfuseki.shiro;

import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.Set;
import org.apache.shiro.authc.AuthenticationToken;

/** Shiro AuthenticationToken carrying identity headers asserted by an authenticated upstream proxy. */
public final class ProxyHeaderToken implements AuthenticationToken {
    private static final long serialVersionUID = 1L;

    private final String subject;
    private final Set<String> groups;

    public ProxyHeaderToken(String subject, Set<String> groups) {
        this.subject = subject;
        this.groups = Collections.unmodifiableSet(new LinkedHashSet<>(groups));
    }

    public String getSubject() {
        return subject;
    }

    public Set<String> getGroups() {
        return groups;
    }

    @Override
    public Object getPrincipal() {
        return new AuthenticatedPrincipal(subject, groups);
    }

    @Override
    public Object getCredentials() {
        return subject;
    }
}
