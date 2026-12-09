"""Win32 helpers for Windows 11 DWM styling, window dragging, monitor clamping, and single-instance."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Any, Callable, Optional
import winreg

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = ctypes.windll.dwmapi
shcore = ctypes.windll.shcore

MDT_EFFECTIVE_DPI = 0

# DWM constants
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_SYSTEMBACKDROP_TYPE = 38

DWMWCP_ROUND = 2
DWMSBT_MAINWINDOW = 2
DWMSBT_TRANSIENTWINDOW = 3

# Window drag / focus constants
WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2
VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
SM_SWAPBUTTON = 23
SM_YVIRTUALSCREEN = 77
SW_RESTORE = 9
SW_SHOW = 5
MONITOR_DEFAULTTONEAREST = 2
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040

GWL_STYLE = -16
GWLP_WNDPROC = -4
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000

WM_NCCALCSIZE = 0x0083
WM_GETMINMAXINFO = 0x0024
WM_EXITSIZEMOVE = 0x0232

WNDPROC_TYPE = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.CallWindowProcW.restype = ctypes.c_ssize_t
user32.CallWindowProcW.argtypes = [
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
]

_SUBCLASS_REFS: dict[int, tuple[object, int]] = {}
_DRAG_LOCK = threading.Lock()
_DRAG_GENERATION = 0
_DRAG_CANCEL = threading.Event()


class MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", wintypes.POINT),
        ("ptMaxSize", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("ptMinTrackSize", wintypes.POINT),
        ("ptMaxTrackSize", wintypes.POINT),
    ]

# Single-instance synchronization
MUTEX_NAME = "Local\\LaptopManagerMutex"
SHOW_EVENT_NAME = "Local\\LaptopManagerShowEvent"
_WEBVIEW2_CLIENT_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_WEBVIEW2_REG_PATHS = (
    (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT_GUID}"),
    (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT_GUID}"),
    (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT_GUID}"),
)
ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0x00000000


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def find_app_hwnd(title: str) -> Optional[int]:
    """Find the top-level HWND belonging to this process matching the window title."""
    current_pid = os.getpid()
    found: list[int] = []

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != current_pid:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if buf.value == title:
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(enum_proc(callback), 0)
    return found[0] if found else None


def apply_windows11_style(hwnd: Optional[int]) -> None:
    """Apply dark mode, 8px rounded corners, and Gunmetal Cyan border styling on Windows 11."""
    if not hwnd:
        return
    try:
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark)
        )
        corner = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner)
        )
        # Border #2C2E33 -> COLORREF 0x00332E2C
        border = ctypes.c_int(0x00332E2C)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_BORDER_COLOR, ctypes.byref(border), ctypes.sizeof(border)
        )
    except OSError:
        pass


def enable_frameless_resize(
    hwnd: Optional[int],
    min_width: int,
    min_height: int,
    on_exit_size_move: Optional[Any] = None,
) -> None:
    """Enable native edge/corner resizing and taskbar-safe maximize bounds on a frameless HWND."""
    if not hwnd or hwnd in _SUBCLASS_REFS:
        return

    old_proc_holder = [0]

    def _wnd_proc(h: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_NCCALCSIZE and wparam:
            return 0
        if msg == WM_GETMINMAXINFO and lparam:
            mmi = ctypes.cast(lparam, ctypes.POINTER(MINMAXINFO)).contents
            scale = get_hwnd_scale(h)
            mmi.ptMinTrackSize.x = int(round(min_width * scale))
            mmi.ptMinTrackSize.y = int(round(min_height * scale))
            hmon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                work = info.rcWork
                mon = info.rcMonitor
                mmi.ptMaxPosition.x = work.left - mon.left
                mmi.ptMaxPosition.y = work.top - mon.top
                mmi.ptMaxSize.x = work.right - work.left
                mmi.ptMaxSize.y = work.bottom - work.top
            return 0
        if msg == WM_EXITSIZEMOVE and on_exit_size_move is not None:
            res = user32.CallWindowProcW(old_proc_holder[0], h, msg, wparam, lparam)
            on_exit_size_move()
            return res
        return user32.CallWindowProcW(old_proc_holder[0], h, msg, wparam, lparam)

    cb = WNDPROC_TYPE(_wnd_proc)
    old_proc = user32.SetWindowLongPtrW(
        hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p).value
    )
    if old_proc:
        old_proc_holder[0] = old_proc
        _SUBCLASS_REFS[hwnd] = (cb, old_proc)
        style = user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
        user32.SetWindowLongPtrW(
            hwnd, GWL_STYLE, style | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
        )
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
        )


def begin_invoke_ui(window_uid: str, fn: Any) -> bool:
    """Marshal a callable onto the pywebview WinForms UI thread via BeginInvoke."""
    try:
        import clr
        clr.AddReference("System")
        from System import Action
        import webview.platforms.winforms as wf

        form = wf.BrowserView.instances.get(window_uid)
        if form is not None and not form.IsDisposed:
            form.BeginInvoke(Action(fn))
            return True
    except Exception:
        pass
    fn()
    return False


def _send_nclbuttondown_with_cursor(hwnd: Optional[int], hit_test_code: int) -> None:
    """Release capture (even across child WebView2 thread) and send WM_NCLBUTTONDOWN at cursor."""
    if not hwnd:
        return
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)

    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    cur_tid = kernel32.GetCurrentThreadId()
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        user32.ReleaseCapture()
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)

    user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, int(hit_test_code), lparam)


def cancel_native_drag() -> None:
    """Stop any active cursor-tracking drag loop immediately."""
    global _DRAG_GENERATION
    with _DRAG_LOCK:
        _DRAG_GENERATION += 1
        _DRAG_CANCEL.set()


def start_native_drag(
    hwnd: Optional[int],
    window_uid: Optional[str] = None,
    on_drag_end: Optional[Callable[[], None]] = None,
) -> Optional[threading.Thread]:
    """Track the live hardware cursor at monitor VSync via SetWindowPos without modal-loop lag.

    Windows' DefWindowProc modal drag loop (WM_NCLBUTTONDOWN + HTCAPTION) on frameless WebView2
    windows queues raw WM_MOUSEMOVE events faster than DWM/Chromium drains them on high-polling
    mice and touchpads. Sampling GetCursorPos once per DwmFlush frame jumps directly to the latest
    cursor coordinate with zero queued lag.
    """
    global _DRAG_GENERATION
    if not hwnd or not user32.IsWindow(hwnd):
        return None

    vk_primary = VK_RBUTTON if user32.GetSystemMetrics(SM_SWAPBUTTON) else VK_LBUTTON
    if not (user32.GetAsyncKeyState(vk_primary) & 0x8000):
        return None

    start_pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(start_pt)):
        return None
    rect = get_window_rect(hwnd)
    if not rect:
        return None
    start_wx, start_wy = rect[0], rect[1]
    v_top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))

    with _DRAG_LOCK:
        _DRAG_GENERATION += 1
        my_gen = _DRAG_GENERATION
        _DRAG_CANCEL.clear()

    def _drag_worker() -> None:
        last_pos = (start_wx, start_wy)
        moved = False
        pending = threading.Event()
        while (
            my_gen == _DRAG_GENERATION
            and not _DRAG_CANCEL.is_set()
            and bool(user32.GetAsyncKeyState(vk_primary) & 0x8000)
            and bool(user32.IsWindow(hwnd))
        ):
            pt = wintypes.POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                nx = start_wx + (pt.x - start_pt.x)
                ny = max(v_top, start_wy + (pt.y - start_pt.y))
                if (nx, ny) != last_pos and not pending.is_set():
                    moved = True
                    last_pos = (nx, ny)
                    pending.set()

                    def _apply_pos(fallback_x: int = nx, fallback_y: int = ny) -> None:
                        try:
                            if my_gen != _DRAG_GENERATION or _DRAG_CANCEL.is_set():
                                return
                            cur = wintypes.POINT()
                            if user32.GetCursorPos(ctypes.byref(cur)):
                                lx = start_wx + (cur.x - start_pt.x)
                                ly = max(v_top, start_wy + (cur.y - start_pt.y))
                            else:
                                lx, ly = fallback_x, fallback_y
                            user32.SetWindowPos(
                                hwnd,
                                0,
                                int(lx),
                                int(ly),
                                0,
                                0,
                                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
                            )
                        finally:
                            pending.clear()

                    if window_uid:
                        begin_invoke_ui(window_uid, _apply_pos)
                    else:
                        _apply_pos()

            try:
                if dwmapi.DwmFlush() != 0:
                    time.sleep(0.008)
            except Exception:
                time.sleep(0.008)

        if moved and on_drag_end is not None and my_gen == _DRAG_GENERATION:
            on_drag_end()

    thread = threading.Thread(target=_drag_worker, daemon=True, name="NativeDragLoop")
    thread.start()
    return thread


def start_native_resize(hwnd: Optional[int], hit_test_code: int) -> None:
    """Begin native Win32 edge or corner resizing from a WebView2 hit-test code (10..17)."""
    if hit_test_code not in (10, 11, 12, 13, 14, 15, 16, 17):
        return
    _send_nclbuttondown_with_cursor(hwnd, hit_test_code)


def focus_hwnd(hwnd: Optional[int]) -> None:
    """Restore and bring an existing window to foreground politely."""
    if not hwnd:
        return
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)
    user32.SetForegroundWindow(hwnd)


def get_hwnd_scale(hwnd: Optional[int]) -> float:
    """Return DPI scale factor for hwnd (1.0, 1.25, 1.5, etc.)."""
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
    if hwnd:
        try:
            dpi = user32.GetDpiForWindow(hwnd)
            if dpi:
                return dpi / 96.0
        except Exception:
            pass
    try:
        sys_dpi = user32.GetDpiForSystem()
        if sys_dpi:
            return sys_dpi / 96.0
    except Exception:
        pass
    return 1.0


def get_monitor_work_area_physical(hwnd: Optional[int]) -> Optional[tuple[int, int, int, int]]:
    """Return physical (left, top, width, height) of the monitor work area (excluding taskbar)."""
    hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) if hwnd else None
    if not hmon:
        hmon = user32.MonitorFromPoint(wintypes.POINT(0, 0), MONITOR_DEFAULTTONEAREST)
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not hmon or not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        return None
    work = info.rcWork
    return (work.left, work.top, work.right - work.left, work.bottom - work.top)


def set_window_bounds_physical(hwnd: Optional[int], x: int, y: int, width: int, height: int) -> None:
    """Atomically move and resize an HWND in physical pixels without covering taskbar."""
    if not hwnd:
        return
    user32.SetWindowPos(hwnd, 0, int(x), int(y), int(width), int(height), SWP_NOZORDER | SWP_SHOWWINDOW)


def get_window_bounds_logical(hwnd: Optional[int]) -> Optional[tuple[int, int, int, int]]:
    """Return (x, y, width, height) in logical DIPs for the given HWND."""
    rect = get_window_rect(hwnd)
    if not rect:
        return None
    scale = get_hwnd_scale(hwnd)
    return (
        int(round(rect[0] / scale)),
        int(round(rect[1] / scale)),
        int(round(rect[2] / scale)),
        int(round(rect[3] / scale)),
    )


def clamp_window_position(x: int, y: int, width: int, height: int) -> tuple[int, int]:
    """Clamp logical window coordinates to the nearest monitor's logical work area."""
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

    scale = 1.0
    try:
        sys_dpi = user32.GetDpiForSystem()
        if sys_dpi:
            scale = sys_dpi / 96.0
    except Exception:
        pass

    phys_cx = int((x + width // 2) * scale)
    phys_cy = int((y + height // 2) * scale)
    pt = wintypes.POINT(phys_cx, phys_cy)
    hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not hmon or not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        return max(0, x), max(0, y)

    try:
        dpi_x = ctypes.c_uint()
        dpi_y = ctypes.c_uint()
        if shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
            if dpi_x.value:
                scale = dpi_x.value / 96.0
    except Exception:
        pass

    work = info.rcWork
    work_left = int(work.left / scale)
    work_top = int(work.top / scale)
    work_right = int(work.right / scale)
    work_bottom = int(work.bottom / scale)

    max_x = max(work_left, work_right - width)
    max_y = max(work_top, work_bottom - height)
    clamped_x = min(max(x, work_left), max_x)
    clamped_y = min(max(y, work_top), max_y)
    return clamped_x, clamped_y


def get_window_rect(hwnd: Optional[int]) -> Optional[tuple[int, int, int, int]]:
    """Return (x, y, width, height) for the given HWND."""
    if not hwnd:
        return None
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


class SingleInstanceGuard:
    """Named Windows mutex + show event for single-instance tray behavior."""

    def __init__(self) -> None:
        self._mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        self.already_running = kernel32.GetLastError() == ERROR_ALREADY_EXISTS
        self._event = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)

    def signal_existing(self) -> None:
        """Ask the running instance to show and focus its window."""
        if self._event:
            kernel32.SetEvent(self._event)

    def wait_for_show_signal(self, timeout_ms: int = 500) -> bool:
        """Wait briefly for another launch to request showing the window."""
        if not self._event:
            return False
        res = kernel32.WaitForSingleObject(self._event, timeout_ms)
        return res == WAIT_OBJECT_0

    def release(self) -> None:
        """Close OS handles on shutdown."""
        if self._event:
            kernel32.CloseHandle(self._event)
            self._event = None
        if self._mutex:
            kernel32.CloseHandle(self._mutex)
            self._mutex = None


def has_webview2_runtime() -> bool:
    """Return True if Microsoft Edge WebView2 Runtime appears installed in Windows Registry."""
    for hive, subkey in _WEBVIEW2_REG_PATHS:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                ver, _ = winreg.QueryValueEx(key, "pv")
                ver_s = str(ver or "").strip()
                if ver_s and ver_s != "0.0.0.0":
                    return True
        except OSError:
            continue
    return False


def show_fatal_error(title: str, message: str) -> None:
    """Display a native Windows error dialog (MB_ICONERROR = 0x10)."""
    try:
        user32.MessageBoxW(None, str(message), str(title), 0x00000010)
    except Exception:
        pass
