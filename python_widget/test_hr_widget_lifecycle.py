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


class _ExitCalled(Exception):
    pass


class ShutdownWaitTests(unittest.TestCase):
    """Exit must keep Tk serving events while the background worker drains."""

    def _run_exit(self, worker, timeout_s):
        import threading
        import time
        import tkinter as tk

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        root.withdraw()
        stopped = threading.Event()
        exits = []
        errors = []

        class FakeLoop:
            @staticmethod
            def is_running():
                return True

            @staticmethod
            def call_soon_threadsafe(callback):
                callback()

        def fake_exit(code):
            exits.append(code)
            root.quit()
            raise _ExitCalled

        def report_callback_exception(exc_type, exc, tb):
            if exc_type is not _ExitCalled:
                errors.append(exc)

        root.report_callback_exception = report_callback_exception
        shutdown_event = SimpleNamespace(
            set=lambda: threading.Thread(
                target=worker, args=(root, stopped), daemon=True
            ).start()
        )
        app = SimpleNamespace(keyboard_sync=SimpleNamespace(broker_stop_confirmed=True))
        with (
            patch.object(hr_widget, "root", root, create=True),
            patch.object(hr_widget, "app", app, create=True),
            patch.object(hr_widget, "_loop_ref", FakeLoop()),
            patch.object(hr_widget, "_shutdown_event", shutdown_event),
            patch.object(hr_widget, "_background_stopped", stopped),
            patch.object(hr_widget, "_shutdown_requested", threading.Event()),
            patch.object(hr_widget, "_shutdown_initiated", False),
            patch.object(hr_widget, "_tray_icon_ref", None),
            patch.object(hr_widget, "SHUTDOWN_WORKER_TIMEOUT_SECONDS", timeout_s),
            patch.object(hr_widget.os, "_exit", fake_exit),
            patch.object(hr_widget.messagebox, "showerror") as showerror,
        ):
            started = time.perf_counter()
            root.after(10, hr_widget.shutdown_bot)
            root.after(int((timeout_s + 3) * 1000), root.quit)  # test safety net
            root.mainloop()
            elapsed = time.perf_counter() - started
            initiated_after = hr_widget._shutdown_initiated
        root.destroy()
        self.assertEqual(errors, [])
        return exits, showerror, elapsed, initiated_after

    def test_worker_tk_calls_during_exit_do_not_deadlock(self):
        def worker(root, stopped):
            # hr_handler marshals each heart-rate packet onto Tk this way.
            root.after(0, lambda: None)
            stopped.set()

        exits, showerror, elapsed, _ = self._run_exit(worker, timeout_s=3.0)

        self.assertEqual(exits, [0])
        showerror.assert_not_called()
        self.assertLess(elapsed, 2.0)

    def test_worker_that_never_stops_keeps_widget_open(self):
        def worker(_root, _stopped):
            pass

        exits, showerror, elapsed, initiated_after = self._run_exit(worker, timeout_s=0.3)

        self.assertEqual(exits, [])
        showerror.assert_called_once()
        self.assertIn("background worker is still active", showerror.call_args.args[1])
        self.assertFalse(initiated_after)
        self.assertGreaterEqual(elapsed, 0.3)


if __name__ == "__main__":
    unittest.main()
