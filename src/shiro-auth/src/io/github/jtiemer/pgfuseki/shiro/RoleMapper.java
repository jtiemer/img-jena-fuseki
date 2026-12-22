package io.github.jtiemer.pgfuseki.shiro;

import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.Set;
import org.apache.shiro.authz.SimpleAuthorizationInfo;

/** Maps dynamic IdP group/role claims to Fuseki Shiro roles and permissions. */
public final class RoleMapper {
    private Set<String> adminGroups = Collections.emptySet();
    private Set<String> writeGroups = Collections.emptySet();
    private Set<String> readGroups = Collections.emptySet();
    private Set<String> backupGroups = Collections.emptySet();

    public static Set<String> parseCsv(String raw) {
        if (raw == null || raw.isBlank()) {
            return Collections.emptySet();
        }
        Set<String> out = new LinkedHashSet<>();
        for (String part : raw.split("[,;]")) {
            String trimmed = part.trim();
            if (!trimmed.isEmpty()) {
                out.add(trimmed);
            }
        }
        return Collections.unmodifiableSet(out);
    }

    public void setAdminGroups(String csv) {
        this.adminGroups = parseCsv(csv);
    }

    public void setWriteGroups(String csv) {
        this.writeGroups = parseCsv(csv);
    }

    public void setReadGroups(String csv) {
        this.readGroups = parseCsv(csv);
    }

    public void setBackupGroups(String csv) {
        this.backupGroups = parseCsv(csv);
    }

    public SimpleAuthorizationInfo buildAuthorizationInfo(Set<String> userGroups) {
        SimpleAuthorizationInfo info = new SimpleAuthorizationInfo();
        if (userGroups == null || userGroups.isEmpty()) {
            return info;
        }
        if (intersects(userGroups, adminGroups)) {
            info.addRole("admin");
            info.addStringPermission("*");
        }
        if (intersects(userGroups, writeGroups)) {
            info.addRole("write");
            info.addStringPermission("sparql:query");
            info.addStringPermission("sparql:update");
            info.addStringPermission("gsp:read");
            info.addStringPermission("gsp:write");
            info.addStringPermission("shacl:validate");
        }
        if (intersects(userGroups, readGroups)) {
            info.addRole("read");
            info.addStringPermission("sparql:query");
            info.addStringPermission("gsp:read");
            info.addStringPermission("shacl:validate");
        }
        if (intersects(userGroups, backupGroups)) {
            info.addRole("backup");
            info.addStringPermission("gsp:read");
        }
        return info;
    }

    private static boolean intersects(Set<String> a, Set<String> b) {
        if (a.isEmpty() || b.isEmpty()) {
            return false;
        }
        for (String item : a) {
            if (b.contains(item)) {
                return true;
            }
        }
        return false;
    }
}
