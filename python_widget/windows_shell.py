"""Windows taskbar, Shell AppUserModelID, icon resolution, and single-instance helpers.

Designed to be safely importable on non-Windows platforms (for unit tests) while
providing full Win32 integration on Windows 10/11.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import uuid
from pathlib import Path

APP_USER_MODEL_ID = "bellsworth.hr_widget.1.0"
APP_DISPLAY_NAME = "BPMsworth HR Widget"
ICON_FILENAME = "mobile_BPMsworth_semibot.ico"
FALLBACK_PNG_FILENAME = "mobile_BPMsworth_semibot3.png"

# Win32 window style constants
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_MINIMIZEBOX = 0x00020000
WS_SYSMENU = 0x00080000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020

WM_GETICON = 0x007F
WM_SETICON = 0x0080
WM_SYSCOMMAND = 0x0112
ICON_SMALL = 0
ICON_BIG = 1
SC_MINIMIZE = 0xF020
SC_RESTORE = 0xF120

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
SM_CXSMICON = 49
SM_CYSMICON = 50
SM_CXICON = 11
SM_CYICON = 12

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000
INFINITE = 0xFFFFFFFF

VT_LPWSTR = 31

_IID_IPROPERTYSTORE_STR = "{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}"
_FMTID_APPUSERMODEL_STR = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"

PKEY_PID_RELAUNCH_COMMAND = 2
PKEY_PID_RELAUNCH_ICON = 3
PKEY_PID_RELAUNCH_DISPLAY_NAME = 4
PKEY_PID_APP_USER_MODEL_ID = 5

# Keep any explicitly loaded HICON handles alive for process lifetime.
_LOADED_HICONS: list[int] = []


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: str) -> "_GUID":
        parsed = uuid.UUID(value)
        guid = cls()
        guid.Data1 = parsed.time_low
        guid.Data2 = parsed.time_mid
        guid.Data3 = parsed.time_hi_version
        guid.Data4 = (ctypes.c_ubyte * 8)(*parsed.bytes[8:])
        return guid


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", _GUID),
        ("pid", ctypes.c_uint32),
    ]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("pwszVal", ctypes.c_void_p),
        ("_pad", ctypes.c_uint64),
    ]


def resolve_app_icon_path(script_dir: str | os.PathLike | None = None) -> Path:
    """Resolve the canonical BPMsworth icon path with portable fallbacks."""
    base_dir = Path(script_dir).resolve() if script_dir is not None else Path(__file__).resolve().parent
    candidates = [
        base_dir / "assets" / ICON_FILENAME,
        base_dir.parent.parent / "@icons" / "ico_desktop" / ICON_FILENAME,
        base_dir / FALLBACK_PNG_FILENAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def resolve_pythonw_executable(executable: str | os.PathLike | None = None) -> str:
    """Return sibling pythonw.exe when running under python.exe on Windows."""
    exe_path = Path(executable if executable is not None else sys.executable)
    if exe_path.name.lower() == "python.exe":
        candidate = exe_path.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe_path)


def build_relaunch_command(
    script_path: str | os.PathLike | None = None,
    executable: str | os.PathLike | None = None,
) -> str:
    """Build the quoted command Windows uses when pinning/relaunching from the taskbar."""
    exe = resolve_pythonw_executable(executable)
    script = (
        Path(script_path).resolve()
        if script_path is not None
        else Path(__file__).resolve().with_name("hr_widget.py")
    )
    return f'"{exe}" "{script}"'


def set_process_app_user_model_id(aumid: str = APP_USER_MODEL_ID) -> bool:
    """Assign an explicit AppUserModelID to the current process on Windows."""
    if os.name != "nt":
        return False
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        hr = shell32.SetCurrentProcessExplicitAppUserModelID(aumid)
        return hr == 0
    except Exception:
        return False


def get_top_level_hwnd(root) -> int:
    """Return the top-level Win32 HWND for a Tk root window (0 if unavailable)."""
    if os.name != "nt" or root is None:
        return 0
    winfo_id = getattr(root, "winfo_id", None)
    if not callable(winfo_id):
        return 0
    try:
        wid = int(winfo_id())
    except Exception:
        return 0
    if not wid:
        return 0
    try:
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        parent = user32.GetParent(ctypes.c_void_p(wid))
        return int(parent) if parent else wid
    except Exception:
        return wid


def set_window_app_properties(
    hwnd: int,
    *,
    aumid: str = APP_USER_MODEL_ID,
    relaunch_command: str | None = None,
    display_name: str | None = APP_DISPLAY_NAME,
    icon_resource: str | None = None,
) -> bool:
    """Set System.AppUserModel.* properties on a top-level window's IPropertyStore."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        shell32 = ctypes.windll.shell32
        shell32.SHGetPropertyStoreForWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long

        iid = _GUID.from_uuid(_IID_IPROPERTYSTORE_STR)
        store_ptr = ctypes.c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(
            ctypes.c_void_p(hwnd),
            ctypes.byref(iid),
            ctypes.byref(store_ptr),
        )
        if hr != 0 or not store_ptr.value:
            return False

        vtable = ctypes.cast(store_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
        set_value_fn = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(_PROPERTYKEY),
            ctypes.POINTER(_PROPVARIANT),
        )(vtable[6])
        commit_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])

        try:
            fmtid = _GUID.from_uuid(_FMTID_APPUSERMODEL_STR)
            props = [
                (PKEY_PID_APP_USER_MODEL_ID, aumid),
                (PKEY_PID_RELAUNCH_COMMAND, relaunch_command),
                (PKEY_PID_RELAUNCH_DISPLAY_NAME, display_name),
                (PKEY_PID_RELAUNCH_ICON, icon_resource),
            ]
            all_ok = True
            for pid, value in props:
                if not value:
                    continue
                key = _PROPERTYKEY(fmtid=fmtid, pid=pid)
                buf = ctypes.create_unicode_buffer(value)
                pv = _PROPVARIANT()
                pv.vt = VT_LPWSTR
                pv.pwszVal = ctypes.addressof(buf)
                if set_value_fn(store_ptr, ctypes.byref(key), ctypes.byref(pv)) != 0:
                    all_ok = False
            commit_hr = commit_fn(store_ptr)
            return all_ok and commit_hr == 0
        finally:
            release_fn(store_ptr)
    except Exception:
        return False


def ensure_window_icons(hwnd: int, icon_path: str | os.PathLike | None, user32=None) -> bool:
    """Ensure WM_SETICON small & big icons are populated on hwnd when using an .ico file."""
    if os.name != "nt" or not hwnd or not icon_path:
        return False
    path = Path(icon_path)
    if path.suffix.lower() != ".ico" or not path.is_file():
        return False
    try:
        u32 = user32 or ctypes.windll.user32
        if user32 is None:
            u32.SendMessageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_void_p,
            ]
            u32.SendMessageW.restype = ctypes.c_void_p
            u32.LoadImageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            u32.LoadImageW.restype = ctypes.c_void_p
        changed = False
        specs = (
            (ICON_SMALL, u32.GetSystemMetrics(SM_CXSMICON) or 16, u32.GetSystemMetrics(SM_CYSMICON) or 16),
            (ICON_BIG, u32.GetSystemMetrics(SM_CXICON) or 32, u32.GetSystemMetrics(SM_CYICON) or 32),
        )
        for icon_type, cx, cy in specs:
            existing = u32.SendMessageW(ctypes.c_void_p(hwnd), WM_GETICON, icon_type, None)
            if existing:
                continue
            hicon = u32.LoadImageW(None, str(path), IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
            if hicon:
                _LOADED_HICONS.append(int(hicon))
                u32.SendMessageW(ctypes.c_void_p(hwnd), WM_SETICON, icon_type, ctypes.c_void_p(hicon))
                changed = True
        return changed
    except Exception:
        return False


def configure_taskbar_window(
    hwnd: int,
    *,
    aumid: str = APP_USER_MODEL_ID,
    relaunch_command: str | None = None,
    display_name: str = APP_DISPLAY_NAME,
    icon_path: str | os.PathLike | None = None,
    user32=None,
) -> bool:
    """Configure an overrideredirect borderless window for normal Windows taskbar behavior.

    Enables taskbar presence (WS_EX_APPWINDOW), clears WS_EX_TOOLWINDOW, enables
    WS_MINIMIZEBOX | WS_SYSMENU so clicking the taskbar button natively focuses and
    minimizes the window (without adding borders), and binds AppUserModel properties.
    """
    if (user32 is None and os.name != "nt") or not hwnd:
        return False
    try:
        u32 = user32 or ctypes.windll.user32
        ex_style = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_ex_style = (ex_style | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW
        u32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex_style)

        style = u32.GetWindowLongW(hwnd, GWL_STYLE)
        new_style = style | WS_MINIMIZEBOX | WS_SYSMENU
        u32.SetWindowLongW(hwnd, GWL_STYLE, new_style)

        u32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER,
        )

        if user32 is None:
            icon_resource = None
            if icon_path:
                ico = Path(icon_path)
                if ico.suffix.lower() == ".ico" and ico.is_file():
                    icon_resource = f"{ico},0"
                    ensure_window_icons(hwnd, ico, user32=u32)
            set_window_app_properties(
                hwnd,
                aumid=aumid,
                relaunch_command=relaunch_command,
                display_name=display_name,
                icon_resource=icon_resource,
            )
        return True
    except Exception:
        return False


def is_window_minimized(hwnd: int, user32=None) -> bool:
    if (user32 is None and os.name != "nt") or not hwnd:
        return False
    try:
        u32 = user32 or ctypes.windll.user32
        return bool(u32.IsIconic(hwnd))
    except Exception:
        return False


def is_window_foreground(hwnd: int, user32=None) -> bool:
    if (user32 is None and os.name != "nt") or not hwnd:
        return False
    try:
        u32 = user32 or ctypes.windll.user32
        return int(u32.GetForegroundWindow()) == int(hwnd)
    except Exception:
        return False


def minimize_window_async(hwnd: int, user32=None) -> bool:
    """Asynchronously minimize hwnd via WM_SYSCOMMAND/SC_MINIMIZE (GIL-safe for Tk)."""
    if (user32 is None and os.name != "nt") or not hwnd:
        return False
    try:
        u32 = user32 or ctypes.windll.user32
        return bool(u32.PostMessageW(hwnd, WM_SYSCOMMAND, SC_MINIMIZE, 0))
    except Exception:
        return False


def restore_window_async(hwnd: int, user32=None) -> bool:
    """Restore hwnd if minimized (GIL-safe via PostMessageW) and bring it to foreground."""
    if (user32 is None and os.name != "nt") or not hwnd:
        return False
    try:
        u32 = user32 or ctypes.windll.user32
        if u32.IsIconic(hwnd):
            u32.PostMessageW(hwnd, WM_SYSCOMMAND, SC_RESTORE, 0)
        u32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


class SingleInstanceGuard:
    """Windows named-mutex single-instance guard with an activation event listener."""

    def __init__(self, name: str = "bellsworth.hr_widget"):
        self.mutex_name = f"Local\\{name}.single_instance"
        self.event_name = f"Local\\{name}.activate_event"
        self._kernel32 = (
            ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
        )
        self._mutex_handle = None
        self._activate_event = None
        self._stop_event = None
        self._listener_thread: threading.Thread | None = None
        self._closed = False

    def acquire_or_signal(self) -> bool:
        """Acquire ownership or signal the existing instance to activate.

        Returns True if this process is the primary instance, False if another
        instance already owns the mutex (and was signaled).
        """
        if self._kernel32 is None:
            return True

        k32 = self._kernel32
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_bool,
            ctypes.c_bool,
            ctypes.c_wchar_p,
        ]
        k32.CreateEventW.restype = ctypes.c_void_p
        k32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p]
        k32.OpenEventW.restype = ctypes.c_void_p
        k32.SetEvent.argtypes = [ctypes.c_void_p]
        k32.SetEvent.restype = ctypes.c_bool
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_bool

        ctypes.set_last_error(0)
        handle = k32.CreateMutexW(None, False, self.mutex_name)
        last_err = ctypes.get_last_error()
        if not handle:
            # Fail open rather than blocking widget startup if mutex creation fails.
            return True

        if last_err == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(handle)
            evt = k32.OpenEventW(EVENT_MODIFY_STATE, False, self.event_name)
            if evt:
                try:
                    k32.SetEvent(evt)
                finally:
                    k32.CloseHandle(evt)
            return False

        self._mutex_handle = handle
        self._activate_event = k32.CreateEventW(None, False, False, self.event_name)
        self._stop_event = k32.CreateEventW(None, True, False, None)
        return True

    def start_listener(self, on_activate) -> bool:
        """Start a daemon thread invoking on_activate whenever a relaunch signals."""
        if (
            self._kernel32 is None
            or not self._activate_event
            or not self._stop_event
            or self._listener_thread is not None
        ):
            return False

        k32 = self._kernel32
        k32.WaitForMultipleObjects.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_bool,
            ctypes.c_uint32,
        ]
        k32.WaitForMultipleObjects.restype = ctypes.c_uint32

        handles = (ctypes.c_void_p * 2)(self._stop_event, self._activate_event)

        def _watch():
            while not self._closed:
                result = k32.WaitForMultipleObjects(2, handles, False, INFINITE)
                if result == WAIT_OBJECT_0:
                    break
                if result == WAIT_OBJECT_0 + 1:
                    if self._closed:
                        break
                    try:
                        on_activate()
                    except Exception:
                        pass
                else:
                    break

        self._listener_thread = threading.Thread(
            target=_watch,
            name="hr_widget-single-instance",
            daemon=True,
        )
        self._listener_thread.start()
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._kernel32 is None:
            return
        k32 = self._kernel32
        if self._stop_event:
            try:
                k32.SetEvent(self._stop_event)
            except Exception:
                pass
        if self._listener_thread is not None and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=1.0)
        for attr in ("_stop_event", "_activate_event", "_mutex_handle"):
            handle = getattr(self, attr, None)
            if handle:
                setattr(self, attr, None)
                try:
                    k32.CloseHandle(handle)
                except Exception:
                    pass
