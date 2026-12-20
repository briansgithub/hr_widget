import asyncio
import json
import os
import socket
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import hr_widget
from sync_link import (
    ROLE_HOST,
    ROLE_MIRROR,
    ROLE_UNLINKED,
    SyncLink,
    format_ws_uri,
    is_tailscale_ipv4,
    is_usable_endpoint_host,
    load_known_peers,
    normalize_endpoint,
    parse_tailscale_status_json,
    save_known_peers,
    should_keep_new_connection,
)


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


def _free_tcp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class EndpointAndTailscaleParsingTests(unittest.TestCase):
    def test_tailscale_status_json_prioritizes_online_android_peers(self):
        raw = json.dumps({
            "Self": {
                "HostName": "machine1",
                "DNSName": "machine1.tail9e50ae.ts.net.",
                "TailscaleIPs": ["100.66.53.20", "fd7a:115c:a1e0::1"],
            },
            "Peer": {
                "p1": {
                    "HostName": "offline-phone",
                    "OS": "android",
                    "Online": False,
                    "TailscaleIPs": ["100.66.1.1"],
                },
                "p2": {
                    "HostName": "bigboy",
                    "OS": "windows",
                    "Online": True,
                    "TailscaleIPs": ["100.99.98.52"],
                },
                "p3": {
                    "HostName": "Pixel 9 Pro",
                    "OS": "android",
                    "Online": True,
                    "TailscaleIPs": ["100.95.230.49", "fd7a:115c:a1e0::2"],
                },
            },
        })
        self_eps, peer_ips = parse_tailscale_status_json(raw)
        self.assertEqual(self_eps, ["100.66.53.20", "machine1.tail9e50ae.ts.net"])
        self.assertEqual(peer_ips, ["100.95.230.49", "100.99.98.52"])

    def test_endpoint_filtering_rejects_link_local_and_loopback(self):
        self.assertTrue(is_tailscale_ipv4("100.95.230.49"))
        self.assertFalse(is_tailscale_ipv4("100.100.100.100"))
        self.assertFalse(is_usable_endpoint_host("127.0.0.1"))
        self.assertFalse(is_usable_endpoint_host("169.254.1.5"))
        self.assertFalse(is_usable_endpoint_host("fe80::1403:ff:fee4:ffff"))
        self.assertFalse(is_usable_endpoint_host("100.100.100.100"))
        self.assertTrue(is_usable_endpoint_host("10.33.33.242"))
        self.assertTrue(is_usable_endpoint_host("100.66.53.20"))
        self.assertTrue(is_usable_endpoint_host("machine1.tail9e50ae.ts.net."))
        self.assertEqual(normalize_endpoint("ws://10.33.33.242:8765"), ("10.33.33.242", 8765))
        self.assertEqual(
            normalize_endpoint("machine1.tail9e50ae.ts.net.", default_port=8765),
            ("machine1.tail9e50ae.ts.net", 8765),
        )
        self.assertEqual(format_ws_uri("fd7a:115c:a1e0::1", 8765), "ws://[fd7a:115c:a1e0::1]:8765")
        self.assertEqual(format_ws_uri("100.66.53.20", 8765), "ws://100.66.53.20:8765")

    def test_simultaneous_dial_tiebreaker_converges_on_single_socket(self):
        # Peer A ("alpha") dials Peer B ("zeta") AND Peer B dials Peer A.
        # "alpha" < "zeta", so A prefers outbound and B prefers inbound (the A->B socket).
        a_keeps_new_inbound = should_keep_new_connection("alpha", "zeta", False, True)
        b_keeps_new_inbound = should_keep_new_connection("zeta", "alpha", False, True)
        self.assertFalse(a_keeps_new_inbound)  # A keeps its outbound A->B
        self.assertTrue(b_keeps_new_inbound)   # B replaces its outbound with inbound A->B

    def test_known_peers_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sync_peers.json")
            save_known_peers([("10.33.33.242", 8765), ("100.95.230.49", 8765), ("127.0.0.1", 8765)], path)
            loaded = load_known_peers(path)
            self.assertEqual(loaded, [("10.33.33.242", 8765), ("100.95.230.49", 8765)])


class TkSyncToggleSchedulingTests(unittest.TestCase):
    def test_on_sync_link_toggle_schedules_request_link_on_event_loop_thread(self):
        scheduled = []

        class FakeLoop:
            def call_soon_threadsafe(self, fn, *args):
                scheduled.append((fn, args))

        widget = hr_widget.HeartRateWidget.__new__(hr_widget.HeartRateWidget)
        widget._updating_sync_var = False
        widget.sync_link_var = SimpleNamespace(get=lambda: True)
        widget.sync_link_checkbox = SimpleNamespace(config=lambda **_kw: None)
        styled = []
        widget._style_toggle = lambda ctrl, on, label: styled.append((on, label))

        fake_link = SimpleNamespace(request_link=lambda force=False: None)
        with (
            patch.object(hr_widget, "sync_link_ref", fake_link),
            patch.object(hr_widget, "_loop_ref", FakeLoop()),
        ):
            widget._on_sync_link_toggle()

        self.assertEqual(scheduled, [(fake_link.request_link, (True,))])
        self.assertEqual(styled, [(True, "Linking…")])


class LiveWebSocketSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_bidirectional_host_and_mirror_and_endpoint_exchange(self):
        port_a = _free_tcp_port()
        port_b = _free_tcp_port()
        bpm_on_a = []
        bpm_on_b = []
        with tempfile.TemporaryDirectory() as tmp:
            peers_a = os.path.join(tmp, "a_peers.json")
            peers_b = os.path.join(tmp, "b_peers.json")
            link_a = SyncLink(
                "machine1",
                "shared-tok",
                port=port_a,
                on_remote_bpm=lambda bpm, phase: bpm_on_a.append((bpm, phase)),
                peers_file=peers_a,
            )
            link_b = SyncLink(
                "Pixel 9 Pro",
                "shared-tok",
                port=port_b,
                on_remote_bpm=lambda bpm, phase: bpm_on_b.append((bpm, phase)),
                peers_file=peers_b,
            )
            link_a._cached_self_tailscale_endpoints = ["100.66.53.20", "machine1.tail9e50ae.ts.net"]
            link_b._cached_self_tailscale_endpoints = ["100.95.230.49"]

            with (
                patch.object(link_a, "_ensure_mdns_current", AsyncMock()),
                patch.object(link_b, "_ensure_mdns_current", AsyncMock()),
                patch("sync_link.discover_tailscale_info", AsyncMock(return_value=([], []))),
            ):
                await link_a.start()
                await link_b.start()
                try:
                    # 1. PC (link_a) is hosting Fitbit, phone (link_b) connects directly.
                    link_a.notify_fitbit_state(True)
                    link_a.notify_bpm(74, 0.5)
                    # Connect directly via loopback using _exchange_hello + _adopt_authenticated_peer
                    # (bypassing loopback self-filter by dialing 127.0.0.1 with mock).
                    import websockets
                    ws = await websockets.connect(f"ws://127.0.0.1:{port_a}")
                    remote = await link_b._exchange_hello(ws)
                    self.assertTrue(
                        await link_b._adopt_authenticated_peer(
                            ws, remote, initiator=True, remote_host="10.33.33.119", remote_port=port_a
                        )
                    )
                    await asyncio.sleep(0.15)
                    self.assertEqual(link_a.role, ROLE_HOST)
                    self.assertEqual(link_b.role, ROLE_MIRROR)
                    self.assertTrue(any(b == 74 for b, _ in bpm_on_b))

                    # Verify Peer B learned Peer A's Tailscale endpoints from hello.
                    saved_b = load_known_peers(peers_b, default_port=port_a)
                    self.assertIn(("100.66.53.20", port_a), saved_b)
                    self.assertIn(("machine1.tail9e50ae.ts.net", port_a), saved_b)

                    # 2. Handoff: PC loses Fitbit, Phone connects to Fitbit -> roles reverse!
                    link_a.notify_fitbit_state(False)
                    await asyncio.sleep(0.1)
                    link_b.notify_fitbit_state(True)
                    await asyncio.sleep(0.1)
                    link_b.notify_bpm(89, 1.25)
                    await asyncio.sleep(0.15)
                    self.assertEqual(link_b.role, ROLE_HOST)
                    self.assertEqual(link_a.role, ROLE_MIRROR)
                    self.assertTrue(any(b == 89 for b, _ in bpm_on_a))
                finally:
                    await link_a.stop()
                    await link_b.stop()


if __name__ == "__main__":
    unittest.main()
