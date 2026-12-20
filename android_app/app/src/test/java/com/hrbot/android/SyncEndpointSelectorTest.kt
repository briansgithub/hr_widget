package com.hrbot.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncEndpointSelectorTest {

    @Test
    fun extractTailscalePeerIpsFiltersSelfDnsAndNonHostRoutes() {
        val routes = listOf(
            "100.66.53.20" to 32,       // machine1
            "100.66.255.104" to 32,     // Pixel 7a
            "100.88.41.108" to 32,      // linux box
            "100.99.98.52" to 32,       // BigBoy
            "100.100.100.100" to 32,    // MagicDNS
            "100.95.230.49" to 32,      // self (Pixel 9 Pro)
            "100.64.0.0" to 10,         // aggregate subnet route, not /32
            "10.33.33.119" to 32        // non-Tailscale LAN IP
        )
        val peers = SyncEndpointSelector.extractTailscalePeerIps(
            routeDestinations = routes,
            selfIps = setOf("100.95.230.49"),
            dnsIps = setOf("100.100.100.100")
        )
        assertEquals(
            listOf("100.66.53.20", "100.66.255.104", "100.88.41.108", "100.99.98.52"),
            peers
        )
    }

    @Test
    fun endpointValidationRejectsLoopbackLinkLocalAndMagicDns() {
        assertTrue(SyncEndpointSelector.isTailscaleIpv4("100.66.53.20"))
        assertFalse(SyncEndpointSelector.isTailscaleIpv4("100.100.100.100"))
        assertFalse(SyncEndpointSelector.isUsableEndpointHost("127.0.0.1"))
        assertFalse(SyncEndpointSelector.isUsableEndpointHost("169.254.12.34"))
        assertFalse(SyncEndpointSelector.isUsableEndpointHost("fe80::1403:ff:fee4:ffff"))
        assertFalse(SyncEndpointSelector.isUsableEndpointHost("fe80::1%wlan0"))
        assertFalse(SyncEndpointSelector.isUsableEndpointHost("100.100.100.100"))
        assertFalse(SyncEndpointSelector.isUsableEndpointHost("localhost"))

        assertTrue(SyncEndpointSelector.isUsableEndpointHost("10.33.33.119"))
        assertTrue(SyncEndpointSelector.isUsableEndpointHost("100.66.53.20"))
        assertTrue(SyncEndpointSelector.isUsableEndpointHost("machine1.tail9e50ae.ts.net."))
    }

    @Test
    fun excludedLocalInterfacesFiltersCellularCgnatAndLoopback() {
        assertTrue(SyncEndpointSelector.isExcludedLocalInterface("rmnet1"))
        assertTrue(SyncEndpointSelector.isExcludedLocalInterface("v4-rmnet_data0"))
        assertTrue(SyncEndpointSelector.isExcludedLocalInterface("ccmni0"))
        assertTrue(SyncEndpointSelector.isExcludedLocalInterface("dummy0"))
        assertTrue(SyncEndpointSelector.isExcludedLocalInterface("lo"))
        assertFalse(SyncEndpointSelector.isExcludedLocalInterface("wlan0"))
        assertFalse(SyncEndpointSelector.isExcludedLocalInterface("tun0"))
    }

    @Test
    fun normalizeAndFormatEndpointsHandlesIpv4Ipv6AndHostnames() {
        assertEquals(
            SyncEndpoint("10.33.33.119", 18765),
            SyncEndpointSelector.normalizeEndpoint("ws://10.33.33.119:18765")
        )
        assertEquals(
            SyncEndpoint("machine1.tail9e50ae.ts.net", 18765),
            SyncEndpointSelector.normalizeEndpoint("machine1.tail9e50ae.ts.net.")
        )
        assertEquals(
            SyncEndpoint("fd7a:115c:a1e0::1", 18765),
            SyncEndpointSelector.normalizeEndpoint("[fd7a:115c:a1e0::1]:18765")
        )
        assertNull(SyncEndpointSelector.normalizeEndpoint("fe80::1403:ff:fee4:ffff"))

        assertEquals(
            "ws://[fd7a:115c:a1e0::1]:18765",
            SyncEndpointSelector.formatWsUrl("fd7a:115c:a1e0::1", 18765)
        )
        assertEquals(
            "ws://100.66.53.20:18765",
            SyncEndpointSelector.formatWsUrl("100.66.53.20", 18765)
        )
    }

    @Test
    fun prioritizeHostsOrdersLanBeforeTailscaleBeforeHostnameAndDropsSelf() {
        val result = SyncEndpointSelector.prioritizeHosts(
            hosts = listOf(
                "fe80::1403:ff:fee4:ffff",
                "machine1.tail9e50ae.ts.net.",
                "100.66.53.20",
                "10.33.33.242",
                "10.33.33.119"
            ),
            selfIps = setOf("10.33.33.242")
        )
        assertEquals(
            listOf("10.33.33.119", "100.66.53.20", "machine1.tail9e50ae.ts.net"),
            result
        )
    }

    @Test
    fun simultaneousDialTieBreakerConvergesBothPeersToSameSocket() {
        // Peer A ("alpha") and Peer B ("zeta") dial each other simultaneously.
        // A ("alpha" < "zeta") prefers outbound (A->B); B prefers inbound (A->B).
        val aReplacesOutboundWithInbound = SyncEndpointSelector.shouldKeepNewConnection(
            localNodeId = "alpha",
            remoteNodeId = "zeta",
            newIsOutbound = false,
            existingIsOutbound = true
        )
        val bReplacesOutboundWithInbound = SyncEndpointSelector.shouldKeepNewConnection(
            localNodeId = "zeta",
            remoteNodeId = "alpha",
            newIsOutbound = false,
            existingIsOutbound = true
        )
        assertFalse(aReplacesOutboundWithInbound)
        assertTrue(bReplacesOutboundWithInbound)
    }

    @Test
    fun mergeKnownEndpointsDeduplicatesKeepingNewestFirst() {
        val merged = SyncEndpointSelector.mergeKnownEndpoints(
            newEndpoints = listOf(
                SyncEndpoint("10.33.33.119", 8765),
                SyncEndpoint("100.66.53.20", 8765)
            ),
            existing = listOf(
                SyncEndpoint("100.66.53.20", 8765),
                SyncEndpoint("machine1.tail9e50ae.ts.net", 8765)
            )
        )
        assertEquals(
            listOf(
                SyncEndpoint("10.33.33.119", 8765),
                SyncEndpoint("100.66.53.20", 8765),
                SyncEndpoint("machine1.tail9e50ae.ts.net", 8765)
            ),
            merged
        )
    }
}
