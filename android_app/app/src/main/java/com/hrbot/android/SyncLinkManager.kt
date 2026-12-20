package com.hrbot.android

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.java_websocket.WebSocket as JWebSocket
import org.java_websocket.handshake.ClientHandshake
import org.java_websocket.server.WebSocketServer
import org.json.JSONArray
import org.json.JSONObject
import java.net.Inet4Address
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.util.ArrayDeque
import java.util.concurrent.Executor
import java.util.concurrent.TimeUnit
import kotlin.random.Random

/**
 * Local-network and Tailscale sync link with a companion device (the desktop
 * widget), so both can share one Fitbit's live heart rate. The Fitbit only
 * accepts one active BLE GATT subscriber at a time, so whichever app actually
 * holds the live connection ("HOST") relays BPM readings to the other
 * ("MIRROR") over Wi-Fi/LAN or Tailscale.
 *
 * Peers are discovered concurrently via:
 *  1. mDNS / DNS-SD (NsdManager, multi-address on API 34+)
 *  2. Tailscale peer routes from Android's VPN LinkProperties
 *  3. Persisted peer endpoints exchanged during handshake (LAN + Tailscale + MagicDNS)
 *
 * Only one peer link is supported at a time.
 */
class SyncLinkManager(
    private val context: Context,
    private val deviceName: String,
    private var token: String,
    private val port: Int = SyncEndpointSelector.DEFAULT_PORT,
    private val onRoleChange: (role: String, peerName: String?) -> Unit,
    private val onStatus: (text: String) -> Unit,
    private val onRemoteBpm: (bpm: Int, phase: Float?) -> Unit,
    private val onDiscordChange: (Boolean) -> Unit = {},
    private val onDiscordGuildsChange: (
        configured: Boolean,
        enabledIds: Set<String>,
        revision: Long,
        source: String
    ) -> Unit = { _, _, _, _ -> }
) {
    companion object {
        private const val TAG = "SyncLink"
        private const val SERVICE_TYPE = "_hrsync._tcp."
        private const val LINK_SEARCH_TIMEOUT_MS = 8_000L
        private const val RECONNECT_DELAY_MS = 3_000L
        private const val PREF_KNOWN_ENDPOINTS = "known_sync_endpoints"
        private const val PREF_LAST_SYNC_IP = "last_sync_ip"

        const val ROLE_UNLINKED = "UNLINKED"
        const val ROLE_HOST = "HOST"
        const val ROLE_MIRROR = "MIRROR"

        private const val DEBUG = false
        private fun dbg(msg: String) {
            if (DEBUG) Log.d(TAG, msg)
        }
    }

    private val handler = Handler(Looper.getMainLooper())
    private val mainExecutor = Executor { runnable -> handler.post(runnable) }
    private val nsdManager = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val connectivityManager =
        context.applicationContext.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
    private val wifiManager =
        context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
    private val multicastLock: WifiManager.MulticastLock? =
        wifiManager?.createMulticastLock("hr_sync_mdns")?.apply { setReferenceCounted(true) }
    private val httpClient = OkHttpClient.Builder()
        .connectTimeout(3, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS) // infinite, for WebSocket
        .build()

    private val nodeId: String = "${sanitize(deviceName)}-${"%08x".format(Random.nextInt())}"

    var role: String = ROLE_UNLINKED
        private set
    val isLinked: Boolean get() = authenticated
    val linkedPeerName: String? get() = peerName
    private var peerName: String? = null
    private var peerNodeId: String? = null
    private var activeIsOutbound = false

    private var fitbitConnected = false
    private var connectedSince: Long? = null
    private var lastLocalBpm = 0
    private var lastLocalPhase: Float? = null
    private var lastLocalBpmAt = 0L
    private var remoteState: JSONObject? = null
    private var authenticated = false
    private val prefs = context.getSharedPreferences("hr_bot_prefs", Context.MODE_PRIVATE)
    private var reconnectEnabled = prefs.getBoolean("sync_link_requested", false)
    private var stopped = false
    private val reconnectRunnable = Runnable { requestLink(force = false) }

    private fun runOnMain(block: () -> Unit) {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            block()
        } else {
            handler.post(block)
        }
    }

    private fun setReconnectEnabled(enabled: Boolean) {
        reconnectEnabled = enabled
        prefs.edit().putBoolean("sync_link_requested", enabled).apply()
        handler.removeCallbacks(reconnectRunnable)
    }

    private fun scheduleReconnect() {
        handler.removeCallbacks(reconnectRunnable)
        if (reconnectEnabled && !stopped && !authenticated) {
            handler.postDelayed(reconnectRunnable, RECONNECT_DELAY_MS)
        }
    }

    private var discordEnabled = false
    private var discordRevision = 0L
    private var discordSource = ""

    private fun discordSetting() = JSONObject().apply {
        put("enabled", discordEnabled)
        put("revision", discordRevision)
        put("source", discordSource)
    }

    fun setDiscordEnabled(enabled: Boolean) = runOnMain {
        discordEnabled = enabled
        discordRevision = maxOf(System.currentTimeMillis(), discordRevision + 1)
        discordSource = deviceName
        if (authenticated) sendJson(discordSetting().put("type", "discord_setting"))
    }

    private fun receiveDiscordSetting(setting: JSONObject?) {
        if (setting == null || setting.opt("enabled") !is Boolean ||
            setting.opt("revision") !is Number || setting.opt("source") !is String
        ) return
        val revision = setting.optLong("revision")
        val source = setting.optString("source")
        if (revision > discordRevision || (revision == discordRevision && source > discordSource)) {
            discordRevision = revision
            discordSource = source
            discordEnabled = setting.getBoolean("enabled")
            onDiscordChange(discordEnabled)
        }
    }

    private val discordGuildSync = DiscordGuildSyncState()

    private fun discordGuildsSetting(): JSONObject {
        val snap = discordGuildSync.snapshot()
        return JSONObject().apply {
            put("configured", snap.configured)
            put("enabled_ids", JSONArray(snap.enabledIds))
            put("revision", snap.revision)
            put("source", snap.source)
        }
    }

    fun seedDiscordGuilds(
        configured: Boolean,
        enabledIds: Set<String>,
        revision: Long,
        source: String
    ) = runOnMain {
        discordGuildSync.seed(configured, enabledIds, revision, source)
    }

    fun setDiscordGuilds(
        configured: Boolean,
        enabledIds: Set<String>,
        revision: Long? = null,
        source: String? = null
    ): DiscordGuildSyncState.Snapshot {
        val snap = discordGuildSync.updateLocal(
            configured = configured,
            enabledIds = enabledIds,
            deviceName = deviceName,
            explicitRevision = revision,
            explicitSource = source
        )
        runOnMain {
            if (authenticated) {
                sendJson(discordGuildsSetting().put("type", "discord_guilds_setting"))
            }
        }
        return snap
    }

    private fun receiveDiscordGuildsSetting(setting: JSONObject?) {
        if (setting == null) return
        val configured = setting.opt("configured") as? Boolean ?: return
        val rawIds = setting.opt("enabled_ids") as? JSONArray ?: return
        val rawRevision = setting.opt("revision")
        if (rawRevision is Boolean || rawRevision !is Number) return
        val revisionDouble = rawRevision.toDouble()
        if (revisionDouble < 0.0 || revisionDouble % 1.0 != 0.0) return
        val revision = rawRevision.toLong()
        val source = setting.opt("source") as? String ?: return

        val parsedIds = ArrayList<String>(rawIds.length())
        for (i in 0 until rawIds.length()) {
            val item = rawIds.opt(i) as? String ?: return
            parsedIds.add(item)
        }

        val accepted = discordGuildSync.receiveRemote(configured, parsedIds, revision, source) ?: return
        onDiscordGuildsChange(
            accepted.configured,
            accepted.enabledIds.toSet(),
            accepted.revision,
            accepted.source
        )
    }

    private var server: HrSyncServer? = null
    private var clientSocket: WebSocket? = null       // active authenticated outbound peer
    private var serverPeerConn: JWebSocket? = null    // active authenticated inbound peer
    private val pendingInboundConns = HashSet<JWebSocket>()
    private val activeProbes = HashSet<WebSocket>()
    private var lastPeerActivityAt: Long = 0

    private val heartbeatRunnable = object : Runnable {
        override fun run() {
            if (authenticated && (clientSocket != null || serverPeerConn != null)) {
                sendJson(JSONObject().apply { put("type", "ping") })

                // Timeout check: 6 seconds of silence = peer lost
                if (lastPeerActivityAt > 0 && System.currentTimeMillis() - lastPeerActivityAt > 6000) {
                    dbg("Link timed out (6s silence); closing.")
                    onPeerLost("timeout", closeSockets = true)
                    return
                }

                handler.postDelayed(this, 2000)
            }
        }
    }

    private var registrationListener: NsdManager.RegistrationListener? = null
    private var registeredServiceName: String? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null
    private val serviceInfoCallbacks = ArrayList<Any>()
    private val legacyResolveQueue = ArrayDeque<NsdServiceInfo>()
    private var legacyResolving = false
    private var linkTimeoutRunnable: Runnable? = null
    private var linking = false
    private var searchGeneration = 0
    private var sawTokenMismatchInSearch = false
    private val triedEndpointsInSearch = HashSet<SyncEndpoint>()
    private var selfIpsInSearch: Set<String> = emptySet()

    // ── Lifecycle ────────────────────────────────────────────────────

    private fun acquireMulticast() {
        try { if (multicastLock?.isHeld != true) multicastLock?.acquire() } catch (_: Exception) {}
    }

    private fun releaseMulticast() {
        try { if (multicastLock?.isHeld == true) multicastLock?.release() } catch (_: Exception) {}
    }

    fun start() = runOnMain {
        stopped = false
        dbg("start() deviceName=$deviceName port=$port")
        server = HrSyncServer(InetSocketAddress(port)).apply {
            isReuseAddr = true
            start()
        }
        dbg("WebSocket server listening on port $port")
        registerService()
        scheduleReconnect()
    }

    fun stop() = runOnMain {
        dbg("stop() called")
        stopped = true
        handler.removeCallbacks(reconnectRunnable)
        finishDiscovery()
        cancelAllProbes()
        for (conn in pendingInboundConns.toList()) {
            try { conn.close(1001, "shutting down") } catch (_: Exception) {}
        }
        pendingInboundConns.clear()
        onPeerLost("shutting down", closeSockets = true)
        unregisterService()
        try { server?.stop(1000) } catch (_: Exception) {}
        server = null
        releaseMulticast()
    }

    fun updateToken(newToken: String) = runOnMain {
        token = newToken
    }

    // ── BLE-side hooks (called by HeartRateService) ─────────────────────

    fun notifyFitbitState(connected: Boolean) = runOnMain {
        dbg("notifyFitbitState(connected=$connected) role=$role")
        fitbitConnected = connected
        connectedSince = if (connected) connectedSince ?: (System.currentTimeMillis() / 1000) else null
        if (!connected) {
            lastLocalBpm = 0
            lastLocalPhase = null
            lastLocalBpmAt = 0L
        }
        if (authenticated && (clientSocket != null || serverPeerConn != null)) {
            sendJson(statusMessage())
        }
        remoteState?.let { negotiateRole(it) }
        if (!connected && role == ROLE_HOST) {
            handler.post { onRemoteBpm(0, null) }
        }
    }

    fun notifyBpm(bpm: Int, phase: Float? = null) = runOnMain {
        lastLocalBpm = bpm
        lastLocalPhase = phase
        lastLocalBpmAt = if (bpm > 0) System.currentTimeMillis() else 0L
        if (role == ROLE_HOST && authenticated && (clientSocket != null || serverPeerConn != null)) {
            dbg("relaying bpm=$bpm phase=$phase to $peerName")
            sendJson(JSONObject().apply {
                put("type", "hr")
                put("bpm", bpm)
                if (phase != null) put("phase", phase)
                put("ts", System.currentTimeMillis())
            })
        }
    }

    // ── Local network & Tailscale endpoint discovery ─────────────────

    private fun collectLocalAddresses(): Pair<List<String>, Set<String>> {
        val lanIps = ArrayList<String>()
        val tailscaleIps = ArrayList<String>()
        val allSelf = HashSet<String>().apply {
            add("127.0.0.1")
            add("::1")
        }

        try {
            val ifaces = NetworkInterface.getNetworkInterfaces()
            while (ifaces != null && ifaces.hasMoreElements()) {
                val iface = ifaces.nextElement()
                val name = iface.name.orEmpty().lowercase()
                val addrs = iface.inetAddresses
                while (addrs.hasMoreElements()) {
                    val addr = addrs.nextElement()
                    val host = addr.hostAddress?.substringBefore('%') ?: continue
                    allSelf.add(host)
                    if (addr !is Inet4Address || !SyncEndpointSelector.isUsableIpv4(host)) continue
                    if (SyncEndpointSelector.isExcludedLocalInterface(name)) continue
                    if (name.startsWith("tun") && SyncEndpointSelector.isTailscaleIpv4(host)) {
                        if (host !in tailscaleIps) tailscaleIps.add(host)
                    } else if (SyncEndpointSelector.isTailscaleIpv4(host)) {
                        if (host !in tailscaleIps) tailscaleIps.add(host)
                    } else {
                        if (host !in lanIps) lanIps.add(host)
                    }
                }
            }
        } catch (_: Exception) {}

        val endpoints = ArrayList<String>()
        for (ip in lanIps + tailscaleIps) {
            if (ip !in endpoints) endpoints.add(ip)
        }
        return endpoints to allSelf
    }

    @Suppress("DEPRECATION")
    private fun discoverTailscalePeerIps(): List<String> {
        val cm = connectivityManager ?: return emptyList()
        val networks = LinkedHashSet<android.net.Network>()
        try { cm.activeNetwork?.let { networks.add(it) } } catch (_: Exception) {}
        try { cm.allNetworks?.let { networks.addAll(it) } } catch (_: Exception) {}

        val discovered = ArrayList<String>()
        for (net in networks) {
            val caps = try { cm.getNetworkCapabilities(net) } catch (_: Exception) { null } ?: continue
            if (!caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) continue
            val lp = try { cm.getLinkProperties(net) } catch (_: Exception) { null } ?: continue

            val selfIps = HashSet<String>()
            for (la in lp.linkAddresses) {
                la.address?.hostAddress?.substringBefore('%')?.let { selfIps.add(it) }
            }
            val dnsIps = HashSet<String>()
            for (dns in lp.dnsServers) {
                dns.hostAddress?.substringBefore('%')?.let { dnsIps.add(it) }
            }
            val routes = ArrayList<Pair<String, Int>>()
            for (route in lp.routes) {
                val dest = route.destination
                val addr = dest.address
                if (addr is Inet4Address) {
                    val host = addr.hostAddress ?: continue
                    routes.add(host to dest.prefixLength)
                }
            }
            for (ip in SyncEndpointSelector.extractTailscalePeerIps(routes, selfIps, dnsIps)) {
                if (ip !in discovered) discovered.add(ip)
            }
        }
        return discovered
    }

    private fun loadKnownEndpoints(): List<SyncEndpoint> {
        val list = ArrayList<SyncEndpoint>()
        val raw = prefs.getString(PREF_KNOWN_ENDPOINTS, null)
        if (!raw.isNullOrEmpty()) {
            try {
                val arr = JSONArray(raw)
                for (i in 0 until arr.length()) {
                    val ep = SyncEndpointSelector.normalizeEndpoint(arr.optString(i), port)
                    if (ep != null && ep !in list) list.add(ep)
                }
            } catch (_: Exception) {}
        }
        val legacyIp = prefs.getString(PREF_LAST_SYNC_IP, null)
        if (!legacyIp.isNullOrEmpty()) {
            SyncEndpointSelector.normalizeEndpoint(legacyIp, port)?.let { ep ->
                if (ep !in list) list.add(ep)
            }
        }
        return list
    }

    private fun rememberPeerEndpoints(
        remoteHost: String?,
        remoteEndpoints: JSONArray?,
        remotePort: Int
    ) {
        val fresh = ArrayList<SyncEndpoint>()
        if (!remoteHost.isNullOrEmpty()) {
            SyncEndpointSelector.normalizeEndpoint(remoteHost, remotePort)?.let { fresh.add(it) }
        }
        if (remoteEndpoints != null) {
            for (i in 0 until remoteEndpoints.length()) {
                val entry = remoteEndpoints.optString(i)
                SyncEndpointSelector.normalizeEndpoint(entry, remotePort)?.let { ep ->
                    if (ep !in fresh) fresh.add(ep)
                }
            }
        }
        if (fresh.isEmpty()) return
        val merged = SyncEndpointSelector.mergeKnownEndpoints(fresh, loadKnownEndpoints())
        val arr = JSONArray()
        for (ep in merged) {
            arr.put("${ep.host}:${ep.port}")
        }
        prefs.edit().putString(PREF_KNOWN_ENDPOINTS, arr.toString()).apply()
    }

    // ── Linking ──────────────────────────────────────────────────────

    fun requestLink(force: Boolean = false) = runOnMain {
        if (stopped) return@runOnMain
        setReconnectEnabled(true)
        if (authenticated && (clientSocket != null || serverPeerConn != null)) {
            onStatus("Already linked to $peerName")
            return@runOnMain
        }
        if (linking) {
            if (!force) return@runOnMain
            finishDiscovery()
            cancelAllProbes()
        }
        linking = true
        searchGeneration += 1
        val gen = searchGeneration
        sawTokenMismatchInSearch = false
        triedEndpointsInSearch.clear()
        selfIpsInSearch = collectLocalAddresses().second

        acquireMulticast()
        dbg("requestLink(gen=$gen): searching LAN (mDNS), Tailscale, and known peers...")
        onStatus("Searching for device (LAN & Tailscale)...")

        // 1. Immediately probe remembered endpoints (LAN + Tailscale + MagicDNS).
        for (ep in loadKnownEndpoints()) {
            scheduleProbe(ep.host, ep.port, gen, "remembered")
        }

        // 2. Immediately probe live Tailscale VPN peer routes.
        for (ip in discoverTailscalePeerIps()) {
            scheduleProbe(ip, port, gen, "tailscale")
        }

        // 3. Browse mDNS in parallel on Wi-Fi / LAN.
        startMdnsDiscovery(gen)

        val timeout = Runnable {
            if (searchGeneration != gen || !linking) return@Runnable
            finishDiscovery()
            cancelAllProbes()
            if (!authenticated && !stopped) {
                if (sawTokenMismatchInSearch) {
                    setReconnectEnabled(false)
                    onStatus("Link rejected: pairing token mismatch")
                } else {
                    onStatus("No device found (checked LAN & Tailscale)")
                    scheduleReconnect()
                }
            }
        }
        linkTimeoutRunnable = timeout
        handler.postDelayed(timeout, LINK_SEARCH_TIMEOUT_MS)
    }

    fun connectManual(host: String) = runOnMain {
        val ep = SyncEndpointSelector.normalizeEndpoint(host, port)
        if (ep == null) {
            onStatus("Invalid host or IP address")
            return@runOnMain
        }
        if (stopped) return@runOnMain
        setReconnectEnabled(true)
        if (authenticated && (clientSocket != null || serverPeerConn != null)) {
            onStatus("Already linked to $peerName")
            return@runOnMain
        }
        rememberPeerEndpoints(ep.host, null, ep.port)
        finishDiscovery()
        cancelAllProbes()

        linking = true
        searchGeneration += 1
        val gen = searchGeneration
        sawTokenMismatchInSearch = false
        triedEndpointsInSearch.clear()
        selfIpsInSearch = collectLocalAddresses().second

        onStatus("Connecting to ${ep.host}:${ep.port}...")
        scheduleProbe(ep.host, ep.port, gen, "manual")

        val timeout = Runnable {
            if (searchGeneration != gen || !linking) return@Runnable
            finishDiscovery()
            cancelAllProbes()
            if (!authenticated && !stopped) {
                if (sawTokenMismatchInSearch) {
                    setReconnectEnabled(false)
                    onStatus("Link rejected: pairing token mismatch")
                } else {
                    onStatus("Couldn't connect to ${ep.host}:${ep.port}")
                    scheduleReconnect()
                }
            }
        }
        linkTimeoutRunnable = timeout
        handler.postDelayed(timeout, 5_000L)
    }

    fun disconnect() = runOnMain {
        setReconnectEnabled(false)
        finishDiscovery()
        cancelAllProbes()
        sendJson(JSONObject().apply { put("type", "bye"); put("reason", "user disconnected") })
        onPeerLost("user disconnected", closeSockets = true)
    }

    private fun startMdnsDiscovery(gen: Int) {
        val listener = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}

            override fun onServiceFound(service: NsdServiceInfo) {
                val discovery = this
                handler.post found@{
                    if (stopped || authenticated || searchGeneration != gen ||
                        discoveryListener !== discovery ||
                        service.serviceName == registeredServiceName
                    ) return@found
                    resolveMdnsService(service, gen, discovery)
                }
            }

            override fun onServiceLost(service: NsdServiceInfo) {}
            override fun onDiscoveryStopped(serviceType: String) {}
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                Log.w(TAG, "mDNS discovery failed to start ($errorCode); Tailscale/known peers still active")
                handler.post {
                    if (discoveryListener === this) {
                        discoveryListener = null
                        releaseMulticast()
                    }
                }
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        }
        discoveryListener = listener
        try {
            nsdManager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (e: Exception) {
            Log.w(TAG, "mDNS discoverServices threw: ${e.message}")
            discoveryListener = null
            releaseMulticast()
        }
    }

    private fun resolveMdnsService(
        service: NsdServiceInfo,
        gen: Int,
        discovery: NsdManager.DiscoveryListener
    ) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            val cb = object : NsdManager.ServiceInfoCallback {
                override fun onServiceInfoCallbackRegistrationFailed(errorCode: Int) {
                    Log.w(TAG, "ServiceInfoCallback registration failed for ${service.serviceName}: $errorCode")
                }

                override fun onServiceUpdated(si: NsdServiceInfo) {
                    if (stopped || authenticated || searchGeneration != gen || discoveryListener !== discovery) {
                        return
                    }
                    val rawHosts = si.hostAddresses.mapNotNull { SyncEndpointSelector.inetAddressToHost(it) }
                    val prioritized = SyncEndpointSelector.prioritizeHosts(rawHosts, selfIpsInSearch)
                    val targetPort = if (si.port in 1..65535) si.port else port
                    dbg("mDNS resolved ${si.serviceName} -> $prioritized:$targetPort")
                    for (host in prioritized) {
                        scheduleProbe(host, targetPort, gen, "mdns:${si.serviceName}")
                    }
                }

                override fun onServiceLost() {}
                override fun onServiceInfoCallbackUnregistered() {}
            }
            serviceInfoCallbacks.add(cb)
            try {
                nsdManager.registerServiceInfoCallback(service, mainExecutor, cb)
            } catch (e: Exception) {
                Log.w(TAG, "registerServiceInfoCallback failed: ${e.message}")
            }
        } else {
            legacyResolveQueue.addLast(service)
            drainLegacyResolveQueue(gen, discovery)
        }
    }

    @Suppress("DEPRECATION")
    private fun drainLegacyResolveQueue(gen: Int, discovery: NsdManager.DiscoveryListener) {
        if (legacyResolving || stopped || authenticated || searchGeneration != gen || discoveryListener !== discovery) {
            return
        }
        val next = legacyResolveQueue.pollFirst() ?: return
        legacyResolving = true
        try {
            nsdManager.resolveService(next, object : NsdManager.ResolveListener {
                override fun onResolveFailed(si: NsdServiceInfo, errorCode: Int) {
                    Log.w(TAG, "Resolve failed for ${si.serviceName}: $errorCode")
                    handler.post {
                        legacyResolving = false
                        drainLegacyResolveQueue(gen, discovery)
                    }
                }

                override fun onServiceResolved(si: NsdServiceInfo) {
                    handler.post {
                        legacyResolving = false
                        if (!stopped && !authenticated && searchGeneration == gen && discoveryListener === discovery) {
                            val host = SyncEndpointSelector.inetAddressToHost(si.host)
                            val targetPort = if (si.port in 1..65535) si.port else port
                            if (host != null) {
                                scheduleProbe(host, targetPort, gen, "mdns:${si.serviceName}")
                            }
                            drainLegacyResolveQueue(gen, discovery)
                        }
                    }
                }
            })
        } catch (e: Exception) {
            Log.w(TAG, "Legacy resolveService threw: ${e.message}")
            legacyResolving = false
            drainLegacyResolveQueue(gen, discovery)
        }
    }

    private fun finishDiscovery() {
        linkTimeoutRunnable?.let { handler.removeCallbacks(it) }
        linkTimeoutRunnable = null
        stopDiscoverySafely()
        releaseMulticast()
        linking = false
    }

    private fun stopDiscoverySafely() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            for (cb in serviceInfoCallbacks) {
                try {
                    nsdManager.unregisterServiceInfoCallback(cb as NsdManager.ServiceInfoCallback)
                } catch (_: Exception) {}
            }
        }
        serviceInfoCallbacks.clear()
        legacyResolveQueue.clear()
        legacyResolving = false
        discoveryListener?.let {
            try { nsdManager.stopServiceDiscovery(it) } catch (_: Exception) {}
        }
        discoveryListener = null
    }

    private fun cancelAllProbes(except: WebSocket? = null) {
        for (ws in activeProbes.toList()) {
            if (ws === except) continue
            activeProbes.remove(ws)
            try { ws.cancel() } catch (_: Exception) {}
        }
    }

    // ── mDNS advertisement ───────────────────────────────────────────

    private fun registerService() {
        val info = NsdServiceInfo().apply {
            serviceName = "${sanitize(deviceName)}-${(1000..9999).random()}"
            serviceType = SERVICE_TYPE
            port = this@SyncLinkManager.port
        }
        val listener = object : NsdManager.RegistrationListener {
            override fun onServiceRegistered(si: NsdServiceInfo) {
                registeredServiceName = si.serviceName
            }

            override fun onRegistrationFailed(si: NsdServiceInfo, errorCode: Int) {
                Log.e(TAG, "mDNS registration failed: $errorCode")
            }

            override fun onServiceUnregistered(si: NsdServiceInfo) {}
            override fun onUnregistrationFailed(si: NsdServiceInfo, errorCode: Int) {}
        }
        registrationListener = listener
        try {
            nsdManager.registerService(info, NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to register mDNS service", e)
        }
    }

    private fun unregisterService() {
        registrationListener?.let { try { nsdManager.unregisterService(it) } catch (_: Exception) {} }
        registrationListener = null
    }

    private fun sanitize(name: String) =
        name.filter { it.isLetterOrDigit() || it == '-' || it == '_' }.ifEmpty { "hr-bot" }

    // ── Outbound candidate probing ───────────────────────────────────

    private fun scheduleProbe(host: String, remotePort: Int, gen: Int, source: String) {
        if (stopped || authenticated || searchGeneration != gen) return
        val ep = SyncEndpointSelector.normalizeEndpoint(host, remotePort) ?: return
        if (ep.host.lowercase() in selfIpsInSearch.map { it.lowercase() } && ep.port == port) return
        if (!triedEndpointsInSearch.add(ep)) return

        val url = SyncEndpointSelector.formatWsUrl(ep.host, ep.port)
        dbg("scheduleProbe(gen=$gen, source=$source): dialing $url")
        val request = Request.Builder().url(url).build()

        lateinit var socket: WebSocket
        socket = httpClient.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                handler.post {
                    if (stopped || webSocket !in activeProbes) {
                        webSocket.close(1000, "cancelled")
                        return@post
                    }
                    webSocket.send(helloMessage().toString())
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                handler.post {
                    when {
                        clientSocket === webSocket -> handleAuthenticatedMessage(text)
                        webSocket in activeProbes -> handleProbeHello(webSocket, text, ep.host, ep.port, gen)
                    }
                }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(code, reason)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                handler.post {
                    activeProbes.remove(webSocket)
                    if (clientSocket === webSocket) {
                        if (reason == "user disconnected") setReconnectEnabled(false)
                        if (reason != "duplicate") {
                            onPeerLost(
                                if (reason == "user disconnected") "peer disconnected" else "link lost",
                                closeSockets = false
                            )
                        }
                    }
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                handler.post {
                    activeProbes.remove(webSocket)
                    if (clientSocket === webSocket) {
                        onPeerLost("link lost", closeSockets = false)
                    }
                }
            }
        })
        activeProbes.add(socket)
    }

    private fun handleProbeHello(
        webSocket: WebSocket,
        raw: String,
        remoteHost: String,
        remotePort: Int,
        gen: Int
    ) {
        val msg = try { JSONObject(raw) } catch (_: Exception) { null }
        if (msg == null || msg.optString("type") != "hello") {
            activeProbes.remove(webSocket)
            webSocket.close(1002, "protocol error")
            return
        }
        if (msg.optString("token") != token) {
            if (searchGeneration == gen) sawTokenMismatchInSearch = true
            activeProbes.remove(webSocket)
            webSocket.close(1008, "token mismatch")
            return
        }
        activeProbes.remove(webSocket)
        adoptAuthenticatedPeer(
            wsClient = webSocket,
            wsServer = null,
            msg = msg,
            remoteHost = remoteHost,
            remotePort = remotePort
        )
    }

    // ── Inbound (server) connection ─────────────────────────────────────

    private inner class HrSyncServer(address: InetSocketAddress) : WebSocketServer(address) {
        override fun onOpen(conn: JWebSocket, handshake: ClientHandshake) {
            handler.post {
                if (stopped) {
                    conn.close(1001, "shutting down")
                    return@post
                }
                pendingInboundConns.add(conn)
                try {
                    conn.send(helloMessage().toString())
                } catch (_: Exception) {
                    pendingInboundConns.remove(conn)
                }
            }
        }

        override fun onMessage(conn: JWebSocket, message: String) {
            handler.post {
                when {
                    serverPeerConn === conn -> handleAuthenticatedMessage(message)
                    conn in pendingInboundConns -> handleInboundHello(conn, message)
                }
            }
        }

        override fun onClose(conn: JWebSocket, code: Int, reason: String, remote: Boolean) {
            handler.post {
                pendingInboundConns.remove(conn)
                if (serverPeerConn === conn) {
                    if (reason == "user disconnected") setReconnectEnabled(false)
                    if (reason != "duplicate") {
                        onPeerLost(
                            if (reason == "user disconnected") "peer disconnected" else "link lost",
                            closeSockets = false
                        )
                    }
                }
            }
        }

        override fun onError(conn: JWebSocket?, ex: Exception) {
            Log.e(TAG, "Sync server error", ex)
        }

        override fun onStart() {}
    }

    private fun handleInboundHello(conn: JWebSocket, raw: String) {
        pendingInboundConns.remove(conn)
        val msg = try { JSONObject(raw) } catch (_: Exception) { null }
        if (msg == null || msg.optString("type") != "hello") {
            try { conn.close(1002, "protocol error") } catch (_: Exception) {}
            return
        }
        if (msg.optString("token") != token) {
            setReconnectEnabled(false)
            onStatus("Link rejected: pairing token mismatch")
            try { conn.close(1008, "token mismatch") } catch (_: Exception) {}
            return
        }
        val remoteHost = try {
            conn.remoteSocketAddress?.address?.hostAddress?.substringBefore('%')
        } catch (_: Exception) { null }
        val remotePort = msg.optInt("port", port).let { if (it in 1..65535) it else port }
        adoptAuthenticatedPeer(
            wsClient = null,
            wsServer = conn,
            msg = msg,
            remoteHost = remoteHost,
            remotePort = remotePort
        )
    }

    // ── Shared peer adoption & protocol handling ─────────────────────

    private fun adoptAuthenticatedPeer(
        wsClient: WebSocket?,
        wsServer: JWebSocket?,
        msg: JSONObject,
        remoteHost: String?,
        remotePort: Int
    ): Boolean {
        val newIsOutbound = wsClient != null
        val remoteDevice = msg.optString("device", "peer")
        val remoteNodeId = msg.optString("node_id", "").ifEmpty { null }
        val effectivePort = msg.optInt("port", remotePort).let { if (it in 1..65535) it else port }

        if (authenticated && (clientSocket != null || serverPeerConn != null)) {
            val samePeer = (remoteNodeId != null && peerNodeId != null && remoteNodeId == peerNodeId) ||
                (remoteDevice.isNotEmpty() && peerName != null && remoteDevice == peerName)
            val keepNew = samePeer && SyncEndpointSelector.shouldKeepNewConnection(
                localNodeId = nodeId,
                remoteNodeId = remoteNodeId ?: remoteDevice,
                newIsOutbound = newIsOutbound,
                existingIsOutbound = activeIsOutbound
            )
            if (keepNew) {
                dbg("simultaneous link tie-break: replacing existing link with outbound=$newIsOutbound")
                val oldClient = clientSocket
                val oldServer = serverPeerConn
                clientSocket = wsClient
                serverPeerConn = wsServer
                activeIsOutbound = newIsOutbound
                peerNodeId = remoteNodeId
                try { oldClient?.close(1000, "duplicate") } catch (_: Exception) {}
                try { oldServer?.close(1000, "duplicate") } catch (_: Exception) {}
            } else {
                val code = if (samePeer) 1000 else 1013
                val reason = if (samePeer) "duplicate" else "busy"
                try { wsClient?.close(code, reason) } catch (_: Exception) {}
                try { wsServer?.close(code, reason) } catch (_: Exception) {}
                return false
            }
        } else {
            clientSocket = wsClient
            serverPeerConn = wsServer
            activeIsOutbound = newIsOutbound
            peerNodeId = remoteNodeId
        }

        authenticated = true
        peerName = remoteDevice
        setReconnectEnabled(true)
        finishDiscovery()
        cancelAllProbes(except = wsClient)
        startPeerHeartbeat()

        rememberPeerEndpoints(remoteHost, msg.optJSONArray("endpoints"), effectivePort)

        negotiateRole(msg)
        handler.post {
            receiveDiscordSetting(msg.optJSONObject("discord_setting"))
            receiveDiscordGuildsSetting(msg.optJSONObject("discord_guilds_setting"))
        }

        // If we are already streaming live Fitbit HR as HOST, push the latest
        // fresh reading immediately so the peer mirror displays it right away.
        val now = System.currentTimeMillis()
        if (role == ROLE_HOST && lastLocalBpm > 0 && (now - lastLocalBpmAt) < 10_000L) {
            sendJson(JSONObject().apply {
                put("type", "hr")
                put("bpm", lastLocalBpm)
                lastLocalPhase?.let { put("phase", it) }
                put("ts", now)
            })
        }
        return true
    }

    private fun helloMessage() = JSONObject().apply {
        val localEndpoints = collectLocalAddresses().first
        put("type", "hello")
        put("discord_setting", discordSetting())
        put("discord_guilds_setting", discordGuildsSetting())
        put("device", deviceName)
        put("node_id", nodeId)
        put("port", port)
        put("endpoints", JSONArray(localEndpoints))
        put("fitbit_connected", fitbitConnected)
        put("connected_since", connectedSince ?: JSONObject.NULL)
        put("token", token)
    }

    private fun statusMessage() = JSONObject().apply {
        put("type", "status")
        put("fitbit_connected", fitbitConnected)
        put("connected_since", connectedSince ?: JSONObject.NULL)
    }

    private fun sendJson(json: JSONObject) {
        val text = json.toString()
        try { clientSocket?.send(text) } catch (_: Exception) {}
        try { serverPeerConn?.let { if (it.isOpen) it.send(text) } } catch (_: Exception) {}
    }

    private fun startPeerHeartbeat() {
        lastPeerActivityAt = System.currentTimeMillis()
        handler.removeCallbacks(heartbeatRunnable)
        handler.postDelayed(heartbeatRunnable, 2000)
    }

    private fun handleAuthenticatedMessage(raw: String) {
        val msg = try { JSONObject(raw) } catch (_: Exception) { return }
        if (!authenticated) return

        lastPeerActivityAt = System.currentTimeMillis()

        val type = msg.optString("type")
        dbg("handleAuthenticatedMessage: type=$type")
        when (type) {
            "discord_setting" -> receiveDiscordSetting(msg)
            "discord_guilds_setting" -> receiveDiscordGuildsSetting(msg)
            "status" -> negotiateRole(msg)
            "ping" -> sendJson(JSONObject().apply { put("type", "pong") })
            "pong" -> { /* Link is alive */ }
            "hr" -> if (role == ROLE_MIRROR) {
                val bpm = msg.optInt("bpm", 0)
                val phase = if (msg.has("phase") && !msg.isNull("phase")) {
                    msg.optDouble("phase").toFloat()
                } else null
                handler.post { onRemoteBpm(bpm, phase) }
            }
            "bye" -> {
                val reason = msg.optString("reason")
                if (reason == "user disconnected") setReconnectEnabled(false)
                onPeerLost(
                    if (reason == "user disconnected") "peer disconnected" else "link lost",
                    closeSockets = true
                )
            }
        }
    }

    private fun negotiateRole(msg: JSONObject) {
        remoteState = msg
        val remoteConnected = msg.optBoolean("fitbit_connected", false)
        val remoteSince = if (msg.isNull("connected_since")) null else msg.optLong("connected_since")

        role = when {
            fitbitConnected && !remoteConnected -> ROLE_HOST
            remoteConnected && !fitbitConnected -> ROLE_MIRROR
            fitbitConnected && remoteConnected -> {
                val mine = connectedSince ?: Long.MAX_VALUE
                val theirs = remoteSince ?: Long.MAX_VALUE
                if (mine <= theirs) ROLE_HOST else ROLE_MIRROR
            }
            else -> ROLE_UNLINKED
        }

        dbg(
            "negotiateRole: mine(connected=$fitbitConnected, since=$connectedSince) " +
                "remote(connected=$remoteConnected, since=$remoteSince) -> $role"
        )
        val negotiatedRole = role
        val negotiatedPeer = peerName
        handler.post { onRoleChange(negotiatedRole, negotiatedPeer) }
        onStatus(
            when (role) {
                ROLE_HOST -> "Sharing HR with $peerName"
                ROLE_MIRROR -> "Mirroring HR from $peerName"
                else -> "Linked to $peerName (waiting for a Fitbit connection)"
            }
        )
    }

    private fun onPeerLost(reason: String, closeSockets: Boolean) {
        dbg("onPeerLost(reason=$reason, closeSockets=$closeSockets)")
        handler.removeCallbacks(heartbeatRunnable)
        authenticated = false
        remoteState = null
        val oldClient = clientSocket
        val oldServer = serverPeerConn
        clientSocket = null
        serverPeerConn = null
        activeIsOutbound = false
        peerNodeId = null
        if (closeSockets) {
            try { oldClient?.close(1000, reason) } catch (_: Exception) {}
            try { oldServer?.close(1000, reason) } catch (_: Exception) {}
        }
        lastPeerActivityAt = 0
        role = ROLE_UNLINKED
        peerName = null
        handler.post {
            onRoleChange(ROLE_UNLINKED, null)
            onStatus("Not linked ($reason)")
        }
        scheduleReconnect()
    }
}
