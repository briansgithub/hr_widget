package com.hrbot.android

/**
 * Versioned last-write-wins register for synchronizing enabled Discord server IDs
 * between the Android app and the Windows desktop widget over SyncLink.
 *
 * Mirrors the exact revision/source comparison semantics of ``sync_link.py``:
 * updates are ordered by ``(revision, source)`` with lexicographic tie-breaking
 * on ``source`` so concurrent edits converge deterministically on both devices.
 */
class DiscordGuildSyncState {

    data class Snapshot(
        val configured: Boolean,
        val enabledIds: List<String>,
        val revision: Long,
        val source: String
    )

    private var configured: Boolean = false
    private var enabledIds: List<String> = emptyList()
    private var revision: Long = 0L
    private var source: String = ""

    @Synchronized
    fun snapshot(): Snapshot = Snapshot(
        configured = configured,
        enabledIds = enabledIds.toList(),
        revision = revision,
        source = source
    )

    @Synchronized
    fun seed(
        configured: Boolean,
        enabledIds: Collection<String>,
        revision: Long,
        source: String
    ) {
        if (revision < 0L) return
        this.configured = configured
        this.enabledIds = if (configured) normalizeIds(enabledIds) else emptyList()
        this.revision = revision
        this.source = source
    }

    @Synchronized
    fun updateLocal(
        configured: Boolean,
        enabledIds: Collection<String>,
        deviceName: String,
        nowMs: Long = System.currentTimeMillis(),
        explicitRevision: Long? = null,
        explicitSource: String? = null
    ): Snapshot {
        val normalized = if (configured) normalizeIds(enabledIds) else emptyList()
        this.configured = configured
        this.enabledIds = normalized
        if (explicitRevision != null &&
            explicitRevision >= 0L &&
            explicitSource != null &&
            isNewer(explicitRevision, explicitSource)
        ) {
            this.revision = explicitRevision
            this.source = explicitSource
        } else {
            this.revision = maxOf(nowMs, this.revision + 1L)
            this.source = deviceName
        }
        return snapshot()
    }

    @Synchronized
    fun receiveRemote(
        configured: Boolean,
        enabledIds: Collection<String>,
        revision: Long,
        source: String
    ): Snapshot? {
        if (revision < 0L) return null
        if (!isNewer(revision, source)) return null
        this.configured = configured
        this.enabledIds = if (configured) normalizeIds(enabledIds) else emptyList()
        this.revision = revision
        this.source = source
        return snapshot()
    }

    private fun isNewer(candidateRevision: Long, candidateSource: String): Boolean {
        return candidateRevision > this.revision ||
            (candidateRevision == this.revision && candidateSource > this.source)
    }

    companion object {
        fun normalizeIds(ids: Collection<String>): List<String> =
            ids.asSequence()
                .map { it.trim() }
                .filter { it.isNotEmpty() }
                .distinct()
                .sorted()
                .toList()
    }
}
