import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import hr_widget
from discord_guilds import DEFAULT_NICKNAME, DiscordGuildSettings, is_valid_guild_id


class _FakeMember:
    def __init__(self, nick=None):
        self.nick = nick
        self.edits = []

    async def edit(self, *, nick):
        self.edits.append(nick)
        self.nick = nick


class _FakeGuild:
    def __init__(self, guild_id, name, nick=None):
        self.id = int(guild_id)
        self.name = name
        self.me = _FakeMember(nick=nick)


class DiscordGuildSettingsTests(unittest.TestCase):
    def test_missing_file_defaults_all_servers_to_enabled_until_first_toggle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            settings = DiscordGuildSettings(path)
            settings.update_known_guilds([
                ("100000000000000001", "Alpha"),
                ("100000000000000002", "Beta"),
            ])

            self.assertFalse(settings.configured)
            self.assertTrue(settings.is_enabled("100000000000000001"))
            self.assertTrue(settings.is_enabled("100000000000000002"))
            self.assertEqual(settings.desired_nickname("100000000000000001", 72), "72 BPM")
            self.assertEqual(settings.summary_counts(), (2, 2))

            # Disabling one server for the first time keeps the other enabled.
            settings.set_enabled("100000000000000002", False)
            self.assertTrue(settings.configured)
            self.assertTrue(settings.is_enabled("100000000000000001"))
            self.assertFalse(settings.is_enabled("100000000000000002"))
            self.assertEqual(settings.desired_nickname("100000000000000002", 72), DEFAULT_NICKNAME)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                ["100000000000000001"],
            )

    def test_loads_existing_json_array_format_and_empty_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text('["1019421805406081055"]', encoding="utf-8")

            settings = DiscordGuildSettings(path)
            self.assertTrue(settings.configured)
            self.assertTrue(settings.is_enabled("1019421805406081055"))
            self.assertFalse(settings.is_enabled("999999999999999999"))
            self.assertEqual(settings.summary_counts(), (1, None))

            settings.set_all(False)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [])

            reloaded = DiscordGuildSettings(path)
            self.assertTrue(reloaded.configured)
            self.assertFalse(reloaded.is_enabled("1019421805406081055"))

    def test_corrupted_file_falls_back_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text("{not-valid-json", encoding="utf-8")
            settings = DiscordGuildSettings(path)
            self.assertFalse(settings.configured)
            self.assertTrue(settings.is_enabled("1019421805406081055"))

    def test_list_entries_orders_discovered_alphabetically_then_saved_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text('["300000000000000003", "100000000000000001"]', encoding="utf-8")
            settings = DiscordGuildSettings(path)
            settings.update_known_guilds([
                ("200000000000000002", "Zeta"),
                ("100000000000000001", "alpha"),
            ])

            entries = settings.list_entries()
            self.assertEqual(
                [(e.id, e.name, e.enabled, e.discovered) for e in entries],
                [
                    ("100000000000000001", "alpha", True, True),
                    ("200000000000000002", "Zeta", False, True),
                    ("300000000000000003", "Server 300000000000000003", True, False),
                ],
            )

    def test_snowflake_validation(self):
        self.assertTrue(is_valid_guild_id("1019421805406081055"))
        self.assertFalse(is_valid_guild_id("abc"))
        self.assertFalse(is_valid_guild_id("12345"))
        self.assertFalse(is_valid_guild_id(""))

    def test_revision_metadata_persists_and_remote_sync_respects_lww(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text('["1019421805406081055"]', encoding="utf-8")

            settings = DiscordGuildSettings(path, device_name="pc")
            self.assertGreaterEqual(settings.revision, 1)
            self.assertEqual(settings.source, "pc")

            # Older remote update is ignored.
            self.assertFalse(settings.apply_remote_sync(True, [], 0, "phone"))
            self.assertEqual(set(settings.enabled_ids), {"1019421805406081055"})

            # Newer remote update supersedes and persists both files.
            newer_rev = settings.revision + 500
            self.assertTrue(
                settings.apply_remote_sync(
                    True,
                    ["2029421805406081056"],
                    newer_rev,
                    "Pixel 7a",
                )
            )
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                ["2029421805406081056"],
            )
            reloaded = DiscordGuildSettings(path, device_name="pc")
            self.assertEqual(reloaded.revision, newer_rev)
            self.assertEqual(reloaded.source, "Pixel 7a")
            self.assertEqual(set(reloaded.enabled_ids), {"2029421805406081056"})


class HeartRateBotGuildFilteringTests(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self, settings, guilds):
        bot = hr_widget.HeartRateBot.__new__(hr_widget.HeartRateBot)
        bot.current_bpm = 78
        bot.last_sent_bpm = -1
        bot.guild_settings = settings
        bot._on_guilds_updated = None
        bot._last_sent_nick_by_guild = {}
        type(bot).guilds = property(lambda self: guilds)
        return bot

    async def test_only_enabled_guilds_receive_bpm_and_disabled_stay_bpmsworth(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text('["1019421805406081055"]', encoding="utf-8")
            settings = DiscordGuildSettings(path)

            enabled_guild = _FakeGuild("1019421805406081055", "Allowed Server")
            disabled_clean = _FakeGuild("2029421805406081056", "Quiet Server", nick=DEFAULT_NICKNAME)
            disabled_stale = _FakeGuild("3039421805406081057", "Previously Enabled", nick="70 BPM")
            guilds = [enabled_guild, disabled_clean, disabled_stale]

            bot = hr_widget.HeartRateBot.__new__(hr_widget.HeartRateBot)
            bot.current_bpm = 78
            bot.last_sent_bpm = -1
            bot.guild_settings = settings
            bot._on_guilds_updated = None
            bot._last_sent_nick_by_guild = {}

            with (
                patch.object(hr_widget, "sync_link_ref", None),
                patch.object(hr_widget.HeartRateBot, "guilds", new=guilds),
            ):
                await bot.sync_all_guild_nicknames(force=False)
                self.assertEqual(enabled_guild.me.edits, ["78 BPM"])
                self.assertEqual(disabled_clean.me.edits, [])
                self.assertEqual(disabled_stale.me.edits, [DEFAULT_NICKNAME])

                # Toggling the quiet server ON updates it immediately.
                settings.set_enabled("2029421805406081056", True)
                await bot.sync_guild_nickname("2029421805406081056")
                self.assertEqual(disabled_clean.me.edits, ["78 BPM"])

                # Toggling it back OFF resets it to BPMsworth immediately.
                settings.set_enabled("2029421805406081056", False)
                await bot.sync_guild_nickname("2029421805406081056")
                self.assertEqual(disabled_clean.me.edits, ["78 BPM", DEFAULT_NICKNAME])

    async def test_mirror_role_never_writes_guild_nicknames(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = DiscordGuildSettings(Path(tmp) / "guild_settings.json")
            guild = _FakeGuild("1019421805406081055", "Allowed Server")
            bot = hr_widget.HeartRateBot.__new__(hr_widget.HeartRateBot)
            bot.current_bpm = 85
            bot.last_sent_bpm = -1
            bot.guild_settings = settings
            bot._on_guilds_updated = None
            bot._last_sent_nick_by_guild = {}

            mirror_link = SimpleNamespace(role=hr_widget.ROLE_MIRROR)
            with (
                patch.object(hr_widget, "sync_link_ref", mirror_link),
                patch.object(hr_widget.HeartRateBot, "guilds", new=[guild]),
            ):
                await bot.sync_all_guild_nicknames(force=True)
                await bot.sync_guild_nickname("1019421805406081055")

            self.assertEqual(guild.me.edits, [])

    async def test_close_discord_resets_only_touched_or_non_default_guilds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text('["1019421805406081055"]', encoding="utf-8")
            settings = DiscordGuildSettings(path)

            enabled_guild = _FakeGuild("1019421805406081055", "Allowed Server", nick="75 BPM")
            untouched_disabled = _FakeGuild("2029421805406081056", "Quiet Server", nick=DEFAULT_NICKNAME)

            bot = SimpleNamespace(
                is_closed=lambda: False,
                guilds=[enabled_guild, untouched_disabled],
                guild_settings=settings,
                _last_sent_nick_by_guild={"1019421805406081055": "75 BPM"},
                change_presence=AsyncMock(),
                close=AsyncMock(),
            )
            with (
                patch.object(hr_widget, "_bot_ref", bot),
                patch.object(hr_widget, "sync_link_ref", None),
                patch.object(hr_widget.asyncio, "sleep", AsyncMock()),
            ):
                await hr_widget._close_discord()

            self.assertEqual(enabled_guild.me.edits, [DEFAULT_NICKNAME])
            self.assertEqual(untouched_disabled.me.edits, [])
            bot.close.assert_awaited_once()


class WidgetDefaultsAndMenuIntegrationTests(unittest.TestCase):
    def test_heartbeat_sound_defaults_off_and_discord_menu_toggles_servers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guild_settings.json"
            path.write_text('["1019421805406081055"]', encoding="utf-8")
            settings = DiscordGuildSettings(path)
            settings.update_known_guilds([
                ("1019421805406081055", "Physics & Friends"),
                ("2029421805406081056", "Late Night Gaming"),
            ])

            root = tk.Tk()
            root.withdraw()
            try:
                widget = hr_widget.HeartRateWidget(
                    root,
                    enable_experimental_clevo_ipc=False,
                    keyboard_sync_default_on=False,
                    guild_settings=settings,
                )
                # Heartbeat sound must default OFF
                self.assertFalse(widget.heartbeat_sound_var.get())
                self.assertIn("○ Heartbeat sound", widget.heartbeat_sound_checkbox.cget("text"))

                # Discord servers button reflects enabled/total count
                self.assertEqual(widget.discord_servers_button.cget("text"), "Discord servers (1/2)…")

                # Context menu exposes Discord Servers cascade with all servers
                menu = widget._build_context_menu()
                try:
                    self.assertEqual(len(menu._servers_menu._guild_vars), 2)
                finally:
                    menu.destroy()

                # Toggling a server updates settings, file, and button label
                widget._set_discord_guild_enabled("2029421805406081056", True)
                self.assertEqual(widget.discord_servers_button.cget("text"), "Discord servers (2/2)…")
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8")),
                    ["1019421805406081055", "2029421805406081056"],
                )

                # Remote sync updates settings and UI without echoing back to peer.
                sent_to_peer = []
                fake_link = SimpleNamespace(
                    role=hr_widget.ROLE_HOST,
                    set_discord_guilds=lambda *args: sent_to_peer.append(args),
                )
                fake_loop = SimpleNamespace(
                    is_running=lambda: True,
                    call_soon_threadsafe=lambda fn, *args: fn(*args),
                )
                with (
                    patch.object(hr_widget, "sync_link_ref", fake_link),
                    patch.object(hr_widget, "_loop_ref", fake_loop),
                    patch.object(hr_widget, "_bot_ref", None),
                ):
                    remote_rev = settings.revision + 100
                    widget.apply_remote_discord_guilds(
                        True,
                        ["2029421805406081056"],
                        remote_rev,
                        "Pixel 7a",
                    )
                    self.assertEqual(sent_to_peer, [])
                    self.assertEqual(widget.discord_servers_button.cget("text"), "Discord servers (1/2)…")

                    # Local edit pushes the new revision to the linked peer.
                    widget._set_discord_guild_enabled("1019421805406081055", True)
                    self.assertEqual(len(sent_to_peer), 1)
                    self.assertEqual(sent_to_peer[0][0], True)
                    self.assertEqual(
                        sent_to_peer[0][1],
                        ["1019421805406081055", "2029421805406081056"],
                    )
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
