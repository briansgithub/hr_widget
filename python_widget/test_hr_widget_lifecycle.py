import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import hr_widget


class _Root:
    def after(self, _delay, callback, *args):
        callback(*args)


class _App:
    def __init__(self):
        self.root = _Root()
        self.updates = []
        self.pulse_phase = 0.0

    def update_data(self, *args):
        self.updates.append(args)


class HeartRateWidgetLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_shutdown_cancels_ble_before_stopping_sync_link(self):
        events = []
        ble_started = asyncio.Event()

        async def fake_scan_and_connect(_app):
            events.append("ble-started")
            ble_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("ble-stopped")

        class FakeSyncLink:
            def __init__(self, *_args, **kwargs):
                self.on_role_change = kwargs["on_role_change"]
                self.on_status = kwargs["on_status"]

            async def start(self):
                events.append("sync-started")

            async def stop(self):
                events.append("sync-stopped")
                self.on_role_change(hr_widget.ROLE_UNLINKED, None)
                self.on_status("Not linked (shutting down)")

        with (
            patch.object(hr_widget, "SyncLink", FakeSyncLink),
            patch.object(hr_widget, "scan_and_connect", fake_scan_and_connect),
            patch.object(hr_widget, "load_or_create_token", return_value="test-token"),
            patch.object(hr_widget, "sync_link_ref", None),
            patch.object(hr_widget, "_bot_ref", None),
            patch.object(hr_widget, "_shutdown_initiated", True),
        ):
            main_task = asyncio.create_task(hr_widget.main_async(_App()))
            await asyncio.wait_for(ble_started.wait(), timeout=1.0)
            hr_widget._shutdown_event.set()
            await asyncio.wait_for(main_task, timeout=1.0)

        self.assertEqual(
            events,
            ["sync-started", "ble-started", "ble-stopped", "sync-stopped"],
        )
        self.assertIsNone(hr_widget._ble_task)

    def test_unchanged_bpm_refreshes_receipt_timestamp(self):
        widget = hr_widget.HeartRateWidget.__new__(hr_widget.HeartRateWidget)
        widget.root = SimpleNamespace(state=lambda: "withdrawn")
        widget.current_bpm = 72
        widget.last_received_bpm = 72
        widget.last_bpm_received_time = 1.0
        widget.status_text = ""
        widget.pulse_phase = 0.0

        with (
            patch.object(hr_widget, "_bot_ref", None),
            patch.object(hr_widget.time, "time", return_value=100.0),
        ):
            widget.update_data("", 72)

        self.assertEqual(widget.current_bpm, 72)
        self.assertEqual(widget.last_bpm_received_time, 100.0)


class WindowTaskbarAndTrayLifecycleTests(unittest.TestCase):
    def _make_widget(self, *, state="normal", viewable=True, topmost=True):
        class FakeRoot:
            def __init__(self):
                self._state = state
                self._viewable = viewable
                self.after_calls = []
                self.cancel_calls = []
                self.deiconify_count = 0
                self.iconify_count = 0
                self.lift_count = 0
                self.focus_count = 0
                self.attrs = {}

            def state(self):
                return self._state

            def winfo_viewable(self):
                return self._viewable

            def after(self, delay, callback, *args):
                self.after_calls.append((delay, callback, args))
                callback(*args)
                return f"job-{len(self.after_calls)}"

            def after_cancel(self, job):
                self.cancel_calls.append(job)

            def deiconify(self):
                self.deiconify_count += 1
                self._state = "normal"
                self._viewable = True

            def iconify(self):
                self.iconify_count += 1
                self._state = "iconic"
                self._viewable = False

            def lift(self):
                self.lift_count += 1

            def focus_force(self):
                self.focus_count += 1

            def attributes(self, name, value):
                self.attrs[name] = value

        widget = hr_widget.HeartRateWidget.__new__(hr_widget.HeartRateWidget)
        widget.root = FakeRoot()
        widget.topmost_var = SimpleNamespace(get=lambda: topmost)
        widget.controls_visible = False
        widget._animate_job = None
        widget._cursor_entered_time = 1.0
        widget._cursor_left_time = 2.0
        widget._animate_calls = 0
        widget._hide_calls = 0
        widget.animate = lambda: setattr(widget, "_animate_calls", widget._animate_calls + 1)
        widget._hide_controls = lambda: setattr(widget, "_hide_calls", widget._hide_calls + 1)
        return widget

    def test_is_window_minimized_or_hidden_treats_iconic_and_withdrawn_as_hidden(self):
        for hidden_state in ("withdrawn", "iconic"):
            widget = self._make_widget(state=hidden_state, viewable=False)
            with patch.object(widget, "_get_window_hwnd", return_value=0):
                self.assertTrue(widget.is_window_minimized_or_hidden())

        visible = self._make_widget(state="normal", viewable=True)
        with (
            patch.object(visible, "_get_window_hwnd", return_value=0x1234),
            patch.object(hr_widget, "is_window_minimized", return_value=False),
        ):
            self.assertFalse(visible.is_window_minimized_or_hidden())

    def test_toggle_window_visibility_minimizes_visible_and_restores_minimized(self):
        widget = self._make_widget(state="normal", viewable=True)
        widget.controls_visible = True
        widget._animate_job = "job-1"

        with (
            patch.object(widget, "_get_window_hwnd", return_value=0x1234),
            patch.object(hr_widget, "is_window_minimized", return_value=False),
            patch.object(hr_widget, "minimize_window_async", return_value=True) as mock_min,
            patch.object(hr_widget.os, "name", "nt"),
        ):
            widget.toggle_window_visibility()

        mock_min.assert_called_once_with(0x1234)
        self.assertEqual(widget._hide_calls, 1)
        self.assertEqual(widget.root.cancel_calls, ["job-1"])
        self.assertIsNone(widget._animate_job)

        widget.root._state = "iconic"
        widget.root._viewable = False
        with (
            patch.object(widget, "_get_window_hwnd", return_value=0x1234),
            patch.object(hr_widget, "restore_window_async", return_value=True) as mock_restore,
            patch.object(hr_widget.os, "name", "nt"),
        ):
            widget.toggle_window_visibility()

        mock_restore.assert_called_once_with(0x1234)
        self.assertEqual(widget.root.lift_count, 1)
        self.assertEqual(widget.root.focus_count, 1)
        self.assertEqual(widget.root.attrs.get("-topmost"), True)
        self.assertEqual(widget._animate_calls, 1)

    def test_relaunch_activation_focuses_unfocused_and_minimizes_foreground(self):
        widget = self._make_widget(state="normal", viewable=True)

        with (
            patch.object(widget, "_get_window_hwnd", return_value=0x1234),
            patch.object(hr_widget, "is_window_minimized", return_value=False),
            patch.object(hr_widget, "is_window_foreground", return_value=False),
            patch.object(hr_widget, "restore_window_async", return_value=True) as mock_restore,
            patch.object(hr_widget.os, "name", "nt"),
        ):
            widget.handle_relaunch_activation()
        mock_restore.assert_called_once_with(0x1234)

        with (
            patch.object(widget, "_get_window_hwnd", return_value=0x1234),
            patch.object(hr_widget, "is_window_minimized", return_value=False),
            patch.object(hr_widget, "is_window_foreground", return_value=True),
            patch.object(hr_widget, "minimize_window_async", return_value=True) as mock_min,
            patch.object(hr_widget.os, "name", "nt"),
        ):
            widget.handle_relaunch_activation()
        mock_min.assert_called_once_with(0x1234)

    def test_map_and_unmap_pause_and_resume_animation(self):
        widget = self._make_widget(state="normal", viewable=True)
        widget._animate_job = "anim-42"

        widget._on_window_unmap(SimpleNamespace(widget=widget.root))
        self.assertEqual(widget.root.cancel_calls, ["anim-42"])
        self.assertIsNone(widget._animate_job)

        widget._on_window_map(SimpleNamespace(widget=widget.root))
        self.assertEqual(widget.root.attrs.get("-topmost"), True)
        self.assertEqual(widget._animate_calls, 1)

    def test_create_tray_image_loads_bpmsworth_icon(self):
        img = hr_widget.create_tray_image()
        self.assertEqual(img.mode, "RGBA")
        # Bundled mobile_BPMsworth_semibot.ico max frame is 256x256 (not the 64x64 red-dot fallback)
        self.assertEqual(img.size, (256, 256))

    def test_setup_tray_icon_schedules_toggle_on_main_thread(self):
        scheduled = []

        class StrictRoot:
            def state(self):
                raise AssertionError("on_toggle must not read Tk state off the main thread")

            def winfo_viewable(self):
                raise AssertionError("on_toggle must not read winfo_viewable off the main thread")

            def after(self, delay, callback, *args):
                scheduled.append((delay, callback, args))

        widget = hr_widget.HeartRateWidget.__new__(hr_widget.HeartRateWidget)
        widget.root = StrictRoot()
        widget.discord_var = SimpleNamespace(get=lambda: False, set=lambda _v: None)
        widget.heartbeat_sound_var = SimpleNamespace(get=lambda: False, set=lambda _v: None)
        widget.topmost_var = SimpleNamespace(get=lambda: True, set=lambda _v: None)
        widget.guild_settings = SimpleNamespace(list_entries=lambda: [])

        captured = {}

        class FakeIcon:
            def __init__(self, name, image, title, menu, action=None):
                captured["name"] = name
                captured["image"] = image
                captured["title"] = title
                captured["menu"] = menu
                captured["action"] = action

            def run(self):
                pass

        class FakeThread:
            def __init__(self, target=None, daemon=None):
                captured["thread_started"] = False

            def start(self):
                captured["thread_started"] = True

        with (
            patch.object(hr_widget.pystray, "Icon", FakeIcon),
            patch.object(hr_widget.threading, "Thread", FakeThread),
        ):
            hr_widget.setup_tray_icon(widget)

        self.assertTrue(captured["thread_started"])
        self.assertEqual(captured["image"].size, (256, 256))
        captured["action"](None, None)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 0)
        self.assertEqual(scheduled[0][1], widget.toggle_window_visibility)

    def test_setup_tray_icon_builds_servers_submenu_with_valid_pystray_arities(self):
        toggled = []

        class ImmediateRoot:
            def after(self, _delay, callback, *args):
                callback(*args)

        entries = [
            SimpleNamespace(id="1019421805406081055", name="Physics & Friends", enabled=True, discovered=True),
            SimpleNamespace(id="2029421805406081056", name="2029421805406081056", enabled=False, discovered=False),
        ]
        enabled_map = {e.id: e.enabled for e in entries}

        widget = hr_widget.HeartRateWidget.__new__(hr_widget.HeartRateWidget)
        widget.root = ImmediateRoot()
        widget.discord_var = SimpleNamespace(get=lambda: True, set=lambda _v: None)
        widget.heartbeat_sound_var = SimpleNamespace(get=lambda: False, set=lambda _v: None)
        widget.topmost_var = SimpleNamespace(get=lambda: True, set=lambda _v: None)
        widget.guild_settings = SimpleNamespace(
            list_entries=lambda: entries,
            is_enabled=lambda gid: enabled_map[gid],
        )
        widget._set_discord_guild_enabled = lambda gid, val: toggled.append((gid, val))

        captured = {}

        class FakeIcon:
            def __init__(self, _name, _image, _title, menu, action=None):
                captured["menu"] = menu

            def run(self):
                pass

        class FakeThread:
            def __init__(self, target=None, daemon=None):
                pass

            def start(self):
                pass

        with (
            patch.object(hr_widget.pystray, "Icon", FakeIcon),
            patch.object(hr_widget.threading, "Thread", FakeThread),
        ):
            hr_widget.setup_tray_icon(widget)

        # Evaluating bool(menu) forces pystray to materialize dynamic submenus and validate
        # every MenuItem action's arity via _assert_action (the exact path icon.run() executes).
        self.assertTrue(bool(captured["menu"]))
        servers_item = next(
            item for item in captured["menu"].items if getattr(item, "text", None) == "Discord Servers"
        )
        submenu_items = list(servers_item.submenu.items)
        self.assertEqual(submenu_items[0].text, "Physics & Friends")
        self.assertTrue(submenu_items[0].checked)
        self.assertFalse(submenu_items[1].checked)
        submenu_items[0](None)
        self.assertEqual(toggled, [("1019421805406081055", False)])


if __name__ == "__main__":
    unittest.main()
