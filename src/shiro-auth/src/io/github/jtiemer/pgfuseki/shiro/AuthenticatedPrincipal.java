package io.github.jtiemer.pgfuseki.shiro;

import java.io.Serializable;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.Set;

/** Immutable authenticated principal carrying dynamic subject and IdP group/role claims. */
public final class AuthenticatedPrincipal implements Serializable {
    private static final long serialVersionUID = 1L;

    private final String subject;
    private final Set<String> groups;

    public AuthenticatedPrincipal(String subject, Set<String> groups) {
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
    public String toString() {
        return subject;
    }
}
