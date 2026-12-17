import unittest
import json
from unittest.mock import AsyncMock

from sync_link import ROLE_HOST, ROLE_MIRROR, ROLE_UNLINKED, SyncLink


def _mirroring_link():
    """A SyncLink that has just negotiated itself into MIRROR: linked to a peer
    that holds the Fitbit, with no relayed reading received yet."""
    link = SyncLink("desktop-pc", "token")
    link.peer_name = "Pixel 7a"
    link._fitbit_connected = False
    link._peer_fitbit_connected = True
    link._peer_connected_since = 1000.0
    link._renegotiate()
    return link


class MirrorStalenessTests(unittest.TestCase):
    """A freshly linked mirror has last_bpm_received_at == 0. Comparing that
    sentinel to time.time() makes it look decades stale, which sent the widget
    straight back to scanning and racing the peer for the Fitbit's one BLE
    slot instead of just showing the relayed heart rate."""

    def test_entering_mirror_stamps_the_grace_anchor(self):
        link = _mirroring_link()
        self.assertEqual(link.role, ROLE_MIRROR)
        self.assertGreater(link.mirror_since, 0)

    def test_fresh_mirror_is_not_stale_before_the_first_reading(self):
        link = _mirroring_link()
        self.assertEqual(link.last_bpm_received_at, 0)
        self.assertFalse(link.mirror_is_stale(now=link.mirror_since))
        self.assertFalse(link.mirror_is_stale(now=link.mirror_since + 29.0))

    def test_silent_mirror_goes_stale_after_the_timeout(self):
        link = _mirroring_link()
        self.assertTrue(link.mirror_is_stale(now=link.mirror_since + 31.0))

    def test_a_relayed_reading_restarts_the_window(self):
        link = _mirroring_link()
        link.last_bpm_received_at = link.mirror_since + 25.0
        self.assertFalse(link.mirror_is_stale(now=link.mirror_since + 50.0))
        self.assertTrue(link.mirror_is_stale(now=link.mirror_since + 60.0))

    def test_only_a_mirror_can_be_stale(self):
        link = _mirroring_link()
        anchor = link.mirror_since

        link._fitbit_connected = True
        link._connected_since = 1.0
        link._renegotiate()
        self.assertEqual(link.role, ROLE_HOST)
        self.assertEqual(link.mirror_since, 0)
        self.assertFalse(link.mirror_is_stale(now=anchor + 3600.0))

    def test_unlinking_clears_the_anchor(self):
        link = _mirroring_link()
        link._peer_fitbit_connected = False
        link._renegotiate()
        self.assertEqual(link.role, ROLE_UNLINKED)
        self.assertEqual(link.mirror_since, 0)

    def test_relinking_after_a_gap_restamps_the_anchor(self):
        link = _mirroring_link()
        first = link.mirror_since

        link._peer_fitbit_connected = False
        link._renegotiate()
        link._peer_fitbit_connected = True
        link._renegotiate()

        self.assertEqual(link.role, ROLE_MIRROR)
        self.assertGreaterEqual(link.mirror_since, first)
        self.assertFalse(link.mirror_is_stale(now=link.mirror_since))


class LinkDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_disconnect_preserves_local_fitbit_and_identifies_intent(self):
        link = SyncLink("desktop", "token")
        link._fitbit_connected = True
        link._connected_since = 1000.0
        link.peer_name = "phone"
        link.role = ROLE_HOST
        socket = AsyncMock()
        link._ws = socket

        await link.disconnect()

        self.assertEqual(json.loads(socket.send.call_args.args[0]), {
            "type": "bye", "reason": "user disconnected"
        })
        socket.close.assert_awaited_once()
        self.assertTrue(link._fitbit_connected)
        self.assertEqual(link._connected_since, 1000.0)
        self.assertEqual(link.role, ROLE_UNLINKED)
        self.assertIsNone(link._ws)


class DiscordSettingTests(unittest.TestCase):
    def test_both_directions_and_stale_reconnect_state(self):
        changes = []
        pc = SyncLink("pc", "token")
        phone = SyncLink("phone", "token", on_discord_change=changes.append)
        pc.set_discord_enabled(True)
        phone.receive_discord_setting(pc.discord_setting())
        self.assertEqual(changes, [True])
        old = pc.discord_setting()
        phone.set_discord_enabled(False)
        pc.receive_discord_setting(phone.discord_setting())
        self.assertFalse(pc.discord_enabled)
        phone.receive_discord_setting(old)
        self.assertFalse(phone.discord_enabled)
        self.assertEqual(changes, [True])  # No echo or stale callback.

    def test_equal_timestamp_has_deterministic_tiebreak(self):
        pc = SyncLink("pc", "token")
        phone = SyncLink("phone", "token")
        a = {"enabled": True, "revision": 10, "source": "pc"}
        b = {"enabled": False, "revision": 10, "source": "phone"}
        for peer, order in ((pc, (a, b)), (phone, (b, a))):
            for update in order:
                peer.receive_discord_setting(update)
        self.assertEqual(pc.discord_setting(), phone.discord_setting())

    def test_invalid_settings_are_ignored(self):
        peer = SyncLink("pc", "token")
        for setting in (None, {}, {"enabled": "false", "revision": 1, "source": "phone"}):
            peer.receive_discord_setting(setting)
        self.assertFalse(peer.discord_enabled)


class DiscordGuildsSettingTests(unittest.TestCase):
    def test_both_directions_and_stale_reconnect_state(self):
        changes = []
        pc = SyncLink("pc", "token")
        phone = SyncLink(
            "phone",
            "token",
            on_discord_guilds_change=lambda c, ids, rev, src: changes.append((c, ids)),
        )
        pc.set_discord_guilds(True, ["1019421805406081055"])
        phone.receive_discord_guilds_setting(pc.discord_guilds_setting())
        self.assertEqual(changes, [(True, ["1019421805406081055"])])

        old = pc.discord_guilds_setting()
        phone.set_discord_guilds(True, [])
        pc.receive_discord_guilds_setting(phone.discord_guilds_setting())
        self.assertTrue(pc.discord_guilds_configured)
        self.assertEqual(pc.discord_guilds_enabled_ids, [])

        # Stale state from before phone's edit is ignored with no callback.
        phone.receive_discord_guilds_setting(old)
        self.assertEqual(phone.discord_guilds_enabled_ids, [])
        self.assertEqual(changes, [(True, ["1019421805406081055"])])

    def test_seeded_configured_peer_propagates_to_unconfigured_peer(self):
        changes = []
        pc = SyncLink("pc", "token")
        pc.seed_discord_guilds(True, ["1019421805406081055"], revision=1000, source="pc")
        phone = SyncLink(
            "phone",
            "token",
            on_discord_guilds_change=lambda c, ids, rev, src: changes.append((c, ids, rev, src)),
        )

        # Unconfigured peer (revision 0) does not overwrite configured peer.
        pc.receive_discord_guilds_setting(phone.discord_guilds_setting())
        self.assertEqual(pc.discord_guilds_enabled_ids, ["1019421805406081055"])

        # Configured peer overwrites unconfigured peer.
        phone.receive_discord_guilds_setting(pc.discord_guilds_setting())
        self.assertEqual(changes, [(True, ["1019421805406081055"], 1000, "pc")])

    def test_equal_timestamp_has_deterministic_tiebreak(self):
        pc = SyncLink("pc", "token")
        phone = SyncLink("phone", "token")
        a = {"configured": True, "enabled_ids": ["111"], "revision": 10, "source": "pc"}
        b = {"configured": True, "enabled_ids": ["222"], "revision": 10, "source": "phone"}
        for peer, order in ((pc, (a, b)), (phone, (b, a))):
            for update in order:
                peer.receive_discord_guilds_setting(update)
        self.assertEqual(pc.discord_guilds_setting(), phone.discord_guilds_setting())
        self.assertEqual(pc.discord_guilds_enabled_ids, ["222"])

    def test_invalid_guild_settings_are_ignored(self):
        peer = SyncLink("pc", "token")
        invalid_payloads = (
            None,
            {},
            {"configured": "true", "enabled_ids": [], "revision": 1, "source": "phone"},
            {"configured": True, "enabled_ids": [123], "revision": 1, "source": "phone"},
            {"configured": True, "enabled_ids": [], "revision": True, "source": "phone"},
            {"configured": True, "enabled_ids": [], "revision": -1, "source": "phone"},
            {"configured": True, "enabled_ids": [], "revision": 1, "source": 42},
        )
        for setting in invalid_payloads:
            peer.receive_discord_guilds_setting(setting)
        self.assertFalse(peer.discord_guilds_configured)
        self.assertEqual(peer.discord_guilds_enabled_ids, [])


if __name__ == "__main__":
    unittest.main()
