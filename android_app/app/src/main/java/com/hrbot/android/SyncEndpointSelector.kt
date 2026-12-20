package com.hrbot.android

import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress

data class SyncEndpoint(val host: String, val port: Int)

/**
 * Pure endpoint-filtering, Tailscale route-extraction, and simultaneous-dial
 * tie-breaking logic shared by [SyncLinkManager] and its JVM unit tests.
 */
object SyncEndpointSelector {
    const val DEFAULT_PORT = 18765
    const val MAX_KNOWN_ENDPOINTS = 24
    const val TAILSCALE_MAGIC_DNS_IP = "100.100.100.100"

    fun isExcludedLocalInterface(ifaceName: String?): Boolean {
        val name = ifaceName.orEmpty().lowercase()
        return name.startsWith("rmnet") ||
            name.startsWith("ccmni") ||
            name.startsWith("dummy") ||
            name.startsWith("v4-rmnet") ||
            name.startsWith("lo")
    }

    fun isTailscaleIpv4(ip: String): Boolean {
        if (ip == TAILSCALE_MAGIC_DNS_IP) return false
        val octets = parseIpv4Octets(ip) ?: return false
        return octets[0] == 100 && octets[1] in 64..127
    }

    fun isUsableIpv4(ip: String): Boolean {
        if (ip == TAILSCALE_MAGIC_DNS_IP) return false
        val octets = parseIpv4Octets(ip) ?: return false
        val a = octets[0]
        val b = octets[1]
        if (a == 0 || a == 127) return false
        if (a == 169 && b == 254) return false // link-local
        if (a in 224..255) return false // multicast / reserved
        return true
    }

    fun isUsableEndpointHost(rawHost: String): Boolean {
        var host = rawHost.trim().trimEnd('.')
        if (host.isEmpty()) return false
        if (host.any { it.isWhitespace() || it == '/' || it == '\\' || it == '@' || it == '?' }) {
            return false
        }
        if (host.startsWith("[") && host.endsWith("]")) {
            host = host.substring(1, host.length - 1)
        }
        if (host.contains('%')) return false // scoped link-local IPv6
        if (host.equals("localhost", ignoreCase = true)) return false

        if (parseIpv4Octets(host) != null) {
            return isUsableIpv4(host)
        }
        if (host.contains(':')) {
            val lowered = host.lowercase()
            if (lowered == "::" || lowered == "::1") return false
            if (lowered.startsWith("fe8") || lowered.startsWith("fe9") ||
                lowered.startsWith("fea") || lowered.startsWith("feb") ||
                lowered.startsWith("ff")
            ) {
                return false
            }
            return try {
                val addr = InetAddress.getByName(host)
                addr is Inet6Address &&
                    !addr.isLoopbackAddress &&
                    !addr.isLinkLocalAddress &&
                    !addr.isAnyLocalAddress &&
                    !addr.isMulticastAddress
            } catch (_: Exception) {
                false
            }
        }
        return true
    }

    fun normalizeEndpoint(raw: String, defaultPort: Int = DEFAULT_PORT): SyncEndpoint? {
        var text = raw.trim()
        if (text.startsWith("ws://", ignoreCase = true)) text = text.substring(5)
        else if (text.startsWith("wss://", ignoreCase = true)) text = text.substring(6)
        val slash = text.indexOf('/')
        if (slash >= 0) text = text.substring(0, slash)
        if (text.isEmpty()) return null

        var host: String
        var port = defaultPort
        if (text.startsWith("[")) {
            val close = text.indexOf(']')
            if (close < 0) return null
            host = text.substring(1, close)
            val rest = text.substring(close + 1)
            if (rest.startsWith(":")) {
                port = rest.substring(1).toIntOrNull() ?: return null
            } else if (rest.isNotEmpty()) {
                return null
            }
        } else if (text.count { it == ':' } == 1) {
            val idx = text.lastIndexOf(':')
            host = text.substring(0, idx)
            port = text.substring(idx + 1).toIntOrNull() ?: return null
        } else {
            host = text
        }

        host = host.trim().trimEnd('.')
        if (port !in 1..65535) return null
        if (!isUsableEndpointHost(host)) return null
        return SyncEndpoint(host, port)
    }

    fun formatWsUrl(host: String, port: Int): String {
        val clean = host.trim().trimEnd('.')
        return if (clean.contains(':') && !clean.startsWith("[")) {
            "ws://[$clean]:$port"
        } else {
            "ws://$clean:$port"
        }
    }

    /**
     * Extracts remote Tailscale peer IPv4 addresses from VPN `/32` host routes
     * in `100.64.0.0/10`, excluding this device's own VPN addresses and DNS servers.
     */
    fun extractTailscalePeerIps(
        routeDestinations: Collection<Pair<String, Int>>,
        selfIps: Set<String>,
        dnsIps: Set<String>
    ): List<String> {
        val excluded = buildSet {
            addAll(selfIps)
            addAll(dnsIps)
            add(TAILSCALE_MAGIC_DNS_IP)
        }
        val peers = ArrayList<String>()
        for ((ip, prefixLen) in routeDestinations) {
            if (prefixLen != 32) continue
            if (ip in excluded) continue
            if (!isTailscaleIpv4(ip)) continue
            if (ip !in peers) peers.add(ip)
        }
        return peers
    }

    /**
     * Filters unusable and self addresses and orders LAN IPv4 first, then
     * Tailscale IPv4, then hostnames/other routable addresses.
     */
    fun prioritizeHosts(hosts: Collection<String>, selfIps: Set<String>): List<String> {
        val selfLower = selfIps.mapTo(HashSet()) { it.lowercase() }
        val lan = ArrayList<String>()
        val tailscale = ArrayList<String>()
        val other = ArrayList<String>()
        for (raw in hosts) {
            val host = raw.trim().trimEnd('.')
            if (!isUsableEndpointHost(host)) continue
            if (host.lowercase() in selfLower) continue
            when {
                isTailscaleIpv4(host) -> if (host !in tailscale) tailscale.add(host)
                isUsableIpv4(host) -> if (host !in lan) lan.add(host)
                else -> if (host !in other) other.add(host)
            }
        }
        return lan + tailscale + other
    }

    fun mergeKnownEndpoints(
        newEndpoints: List<SyncEndpoint>,
        existing: List<SyncEndpoint>,
        maxCount: Int = MAX_KNOWN_ENDPOINTS
    ): List<SyncEndpoint> {
        val merged = ArrayList<SyncEndpoint>()
        for (ep in newEndpoints + existing) {
            if (!isUsableEndpointHost(ep.host) || ep.port !in 1..65535) continue
            if (ep !in merged) merged.add(ep)
            if (merged.size >= maxCount) break
        }
        return merged
    }

    /**
     * Deterministic tie-breaker for simultaneous bidirectional dial races.
     * Matches `should_keep_new_connection` in Python's `sync_link.py`:
     * lexicographically smaller `nodeId` keeps its outbound connection;
     * larger `nodeId` keeps its inbound connection.
     */
    fun shouldKeepNewConnection(
        localNodeId: String,
        remoteNodeId: String,
        newIsOutbound: Boolean,
        existingIsOutbound: Boolean
    ): Boolean {
        if (newIsOutbound == existingIsOutbound) return false
        if (localNodeId.isEmpty() || remoteNodeId.isEmpty() || localNodeId == remoteNodeId) {
            return false
        }
        val preferOutbound = localNodeId < remoteNodeId
        return newIsOutbound == preferOutbound
    }

    fun inetAddressToHost(addr: InetAddress?): String? {
        if (addr == null) return null
        val host = addr.hostAddress ?: return null
        return when (addr) {
            is Inet4Address -> host.takeIf { isUsableIpv4(it) }
            is Inet6Address -> host.substringBefore('%').takeIf { isUsableEndpointHost(it) }
            else -> host.takeIf { isUsableEndpointHost(it) }
        }
    }

    private fun parseIpv4Octets(ip: String): IntArray? {
        val parts = ip.split('.')
        if (parts.size != 4) return null
        val octets = IntArray(4)
        for (i in 0 until 4) {
            val part = parts[i]
            if (part.isEmpty() || part.length > 3) return null
            val v = part.toIntOrNull() ?: return null
            if (v !in 0..255) return null
            octets[i] = v
        }
        return octets
    }
}
