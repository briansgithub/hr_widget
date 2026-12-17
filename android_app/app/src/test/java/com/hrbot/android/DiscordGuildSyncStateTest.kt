package com.hrbot.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class DiscordGuildSyncStateTest {

    @Test
    fun bidirectionalUpdatesAndStaleReconnectAreReconciled() {
        val phone = DiscordGuildSyncState()
        val pc = DiscordGuildSyncState()

        val pcUpdate = pc.updateLocal(
            configured = true,
            enabledIds = listOf("1019421805406081055"),
            deviceName = "pc",
            nowMs = 1000L
        )
        val acceptedOnPhone = phone.receiveRemote(
            pcUpdate.configured,
            pcUpdate.enabledIds,
            pcUpdate.revision,
            pcUpdate.source
        )
        assertNotNull(acceptedOnPhone)
        assertTrue(acceptedOnPhone!!.configured)
        assertEquals(listOf("1019421805406081055"), acceptedOnPhone.enabledIds)

        // Phone clears all enabled servers later.
        val phoneUpdate = phone.updateLocal(
            configured = true,
            enabledIds = emptyList(),
            deviceName = "phone",
            nowMs = 2000L
        )
        val acceptedOnPc = pc.receiveRemote(
            phoneUpdate.configured,
            phoneUpdate.enabledIds,
            phoneUpdate.revision,
            phoneUpdate.source
        )
        assertNotNull(acceptedOnPc)
        assertTrue(acceptedOnPc!!.configured)
        assertEquals(emptyList<String>(), acceptedOnPc.enabledIds)

        // Stale PC snapshot is rejected by phone.
        assertNull(
            phone.receiveRemote(
                pcUpdate.configured,
                pcUpdate.enabledIds,
                pcUpdate.revision,
                pcUpdate.source
            )
        )
        assertEquals(emptyList<String>(), phone.snapshot().enabledIds)
    }

    @Test
    fun seededConfiguredPeerWinsOverUnconfiguredPeer() {
        val pc = DiscordGuildSyncState().apply {
            seed(true, listOf("1019421805406081055"), revision = 500L, source = "pc")
        }
        val freshPhone = DiscordGuildSyncState()

        val freshSnap = freshPhone.snapshot()
        assertFalse(freshSnap.configured)
        assertNull(
            pc.receiveRemote(
                freshSnap.configured,
                freshSnap.enabledIds,
                freshSnap.revision,
                freshSnap.source
            )
        )

        val pcSnap = pc.snapshot()
        val applied = freshPhone.receiveRemote(
            pcSnap.configured,
            pcSnap.enabledIds,
            pcSnap.revision,
            pcSnap.source
        )
        assertNotNull(applied)
        assertEquals(listOf("1019421805406081055"), applied!!.enabledIds)
    }

    @Test
    fun equalTimestampTiebreakMatchesPythonDeterministically() {
        val a = DiscordGuildSyncState.Snapshot(true, listOf("111"), 10L, "pc")
        val b = DiscordGuildSyncState.Snapshot(true, listOf("222"), 10L, "phone")

        val peer1 = DiscordGuildSyncState()
        peer1.receiveRemote(a.configured, a.enabledIds, a.revision, a.source)
        peer1.receiveRemote(b.configured, b.enabledIds, b.revision, b.source)

        val peer2 = DiscordGuildSyncState()
        peer2.receiveRemote(b.configured, b.enabledIds, b.revision, b.source)
        peer2.receiveRemote(a.configured, a.enabledIds, a.revision, a.source)

        assertEquals(peer1.snapshot(), peer2.snapshot())
        assertEquals(listOf("222"), peer1.snapshot().enabledIds)
    }

    @Test
    fun normalizesDuplicatesWhitespaceAndRejectsNegativeRevision() {
        val state = DiscordGuildSyncState()
        val snap = state.updateLocal(
            configured = true,
            enabledIds = listOf(" 222 ", "111", "222", "", "   "),
            deviceName = "phone",
            nowMs = 100L
        )
        assertEquals(listOf("111", "222"), snap.enabledIds)
        assertNull(state.receiveRemote(true, listOf("999"), -1L, "pc"))
    }
}
