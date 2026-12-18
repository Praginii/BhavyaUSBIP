package org.cgutman.usbip.server;

import java.math.BigInteger;
import java.security.SecureRandom;
import java.util.HashMap;
import java.util.Map;

/** A short-lived capability carried in USB/IP's 32-byte bus ID field.
 * The Windows driver echoes this opaque string without parsing it. */
public final class TunnelAccess {
    private final SecureRandom random = new SecureRandom();
    private final Map<String, String> aliases = new HashMap<>();

    public synchronized String grant(String bus) {
        String existing = aliases.get(bus);
        if (existing != null) return existing;
        String alias = "1-" + new BigInteger(144, random).toString(36);
        aliases.put(bus, alias);
        return alias;
    }

    public synchronized String resolve(String alias) {
        for (Map.Entry<String, String> item : aliases.entrySet()) {
            if (item.getValue().equals(alias)) return item.getKey();
        }
        return null;
    }

    public synchronized void revoke(String bus) { aliases.remove(bus); }
    public synchronized void clear() { aliases.clear(); }
}
