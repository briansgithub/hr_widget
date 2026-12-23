import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import windows_shell as ws


class _FakeUser32:
    def __init__(self, *, style=0, ex_style=0, iconic=False, foreground_hwnd=0):
        self.style = style
        self.ex_style = ex_style
        self.iconic = iconic
        self.foreground_hwnd = foreground_hwnd
        self.set_window_long_calls = []
        self.set_window_pos_calls = []
        self.post_message_calls = []
        self.show_window_calls = []
        self.set_foreground_calls = []

    def GetWindowLongW(self, hwnd, index):
        if index == ws.GWL_EXSTYLE:
            return self.ex_style
        if index == ws.GWL_STYLE:
            return self.style
        return 0

    def SetWindowLongW(self, hwnd, index, value):
        self.set_window_long_calls.append((hwnd, index, value))
        if index == ws.GWL_EXSTYLE:
            self.ex_style = value
        elif index == ws.GWL_STYLE:
            self.style = value
        return value

    def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
        self.set_window_pos_calls.append((hwnd, insert_after, x, y, cx, cy, flags))
        return 1

    def IsIconic(self, hwnd):
        return 1 if self.iconic else 0

    def GetForegroundWindow(self):
        return self.foreground_hwnd

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        self.post_message_calls.append((hwnd, msg, wparam, lparam))
        if msg == ws.WM_SYSCOMMAND and wparam == ws.SC_MINIMIZE:
            self.iconic = True
        elif msg == ws.WM_SYSCOMMAND and wparam == ws.SC_RESTORE:
            self.iconic = False
        return 1

    def ShowWindow(self, hwnd, cmd):
        self.show_window_calls.append((hwnd, cmd))
        return 1

    def SetForegroundWindow(self, hwnd):
        self.set_foreground_calls.append(hwnd)
        self.foreground_hwnd = hwnd
        return 1


class WindowsShellIconAndPathTests(unittest.TestCase):
    def test_bundled_bpmsworth_icon_exists_and_is_multi_size_ico(self):
        icon_path = ws.resolve_app_icon_path()
        self.assertTrue(icon_path.is_file(), f"Missing icon asset: {icon_path}")
        self.assertEqual(icon_path.name, ws.ICON_FILENAME)
        self.assertEqual(icon_path.parent.name, "assets")

        from PIL import Image

        with Image.open(icon_path) as img:
            sizes = img.info.get("sizes", set())
            self.assertIn((16, 16), sizes)
            self.assertIn((32, 32), sizes)
            rgba = img.convert("RGBA")
            self.assertEqual(rgba.mode, "RGBA")

    def test_icon_resolution_falls_back_in_priority_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script_dir = root / "hr_widget" / "python_widget"
            script_dir.mkdir(parents=True)

            # Fallback 3: PNG inside python_widget
            png = script_dir / ws.FALLBACK_PNG_FILENAME
            png.write_bytes(b"png")
            self.assertEqual(ws.resolve_app_icon_path(script_dir), png)

            # Fallback 2: workspace @icons/ico_desktop
            ws_ico = root / "@icons" / "ico_desktop" / ws.ICON_FILENAME
            ws_ico.parent.mkdir(parents=True)
            ws_ico.write_bytes(b"ico")
            self.assertEqual(ws.resolve_app_icon_path(script_dir), ws_ico)

            # Priority 1: bundled assets/mobile_BPMsworth_semibot.ico
            bundled = script_dir / "assets" / ws.ICON_FILENAME
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"ico2")
            self.assertEqual(ws.resolve_app_icon_path(script_dir), bundled)

    def test_resolve_pythonw_prefers_sibling_pythonw(self):
        with tempfile.TemporaryDirectory() as tmp:
            py = Path(tmp) / "python.exe"
            pyw = Path(tmp) / "pythonw.exe"
            py.write_bytes(b"")
            pyw.write_bytes(b"")
            self.assertEqual(ws.resolve_pythonw_executable(py), str(pyw))
            self.assertEqual(ws.resolve_pythonw_executable(pyw), str(pyw))


class WindowsShellTaskbarStyleTests(unittest.TestCase):
    def test_configure_taskbar_window_enables_appwindow_and_minimizebox(self):
        fake = _FakeUser32(style=0x80000000, ex_style=ws.WS_EX_TOOLWINDOW)
        ok = ws.configure_taskbar_window(0x1234, user32=fake)
        self.assertTrue(ok)
        self.assertTrue(fake.ex_style & ws.WS_EX_APPWINDOW)
        self.assertFalse(fake.ex_style & ws.WS_EX_TOOLWINDOW)
        self.assertTrue(fake.style & ws.WS_MINIMIZEBOX)
        self.assertTrue(fake.style & ws.WS_SYSMENU)
        self.assertEqual(len(fake.set_window_pos_calls), 1)
        self.assertTrue(fake.set_window_pos_calls[0][6] & ws.SWP_FRAMECHANGED)

    def test_minimize_uses_postmessage_sc_minimize_not_synchronous_showwindow(self):
        fake = _FakeUser32(iconic=False)
        ok = ws.minimize_window_async(0x1234, user32=fake)
        self.assertTrue(ok)
        self.assertEqual(
            fake.post_message_calls,
            [(0x1234, ws.WM_SYSCOMMAND, ws.SC_MINIMIZE, 0)],
        )
        self.assertEqual(fake.show_window_calls, [])
        self.assertTrue(ws.is_window_minimized(0x1234, user32=fake))

    def test_restore_posts_sc_restore_when_iconic_and_focuses(self):
        fake = _FakeUser32(iconic=True)
        ok = ws.restore_window_async(0x1234, user32=fake)
        self.assertTrue(ok)
        self.assertEqual(
            fake.post_message_calls,
            [(0x1234, ws.WM_SYSCOMMAND, ws.SC_RESTORE, 0)],
        )
        self.assertEqual(fake.set_foreground_calls, [0x1234])
        self.assertTrue(ws.is_window_foreground(0x1234, user32=fake))


@unittest.skipUnless(os.name == "nt", "Windows-only Win32 integration tests")
class WindowsNativeIntegrationTests(unittest.TestCase):
    def test_single_instance_guard_signals_primary_on_second_acquire(self):
        guard_name = f"bellsworth.hr_widget.test.{os.getpid()}.{id(self)}"
        primary = ws.SingleInstanceGuard(name=guard_name)
        secondary = ws.SingleInstanceGuard(name=guard_name)
        activated = threading.Event()
        try:
            self.assertTrue(primary.acquire_or_signal())
            self.assertTrue(primary.start_listener(activated.set))
            self.assertFalse(secondary.acquire_or_signal())
            self.assertTrue(activated.wait(timeout=2.0), "Secondary launch did not signal primary")
        finally:
            secondary.close()
            primary.close()

    def test_window_property_store_accepts_aumid_and_relaunch_props_on_real_tk_hwnd(self):
        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            root.geometry("180x80+250+250")
            root.overrideredirect(True)
            root.update_idletasks()
            hwnd = ws.get_top_level_hwnd(root)
            self.assertNotEqual(hwnd, 0)
            ico = ws.resolve_app_icon_path()
            ok = ws.set_window_app_properties(
                hwnd,
                aumid=ws.APP_USER_MODEL_ID,
                relaunch_command=ws.build_relaunch_command(),
                display_name=ws.APP_DISPLAY_NAME,
                icon_resource=f"{ico},0",
            )
            self.assertTrue(ok)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
