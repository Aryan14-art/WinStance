"""Win32 helpers for Windows 11 DWM styling, window dragging, monitor clamping, and single-instance."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import Optional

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
SW_RESTORE = 9
SW_SHOW = 5
MONITOR_DEFAULTTONEAREST = 2

# Single-instance synchronization
MUTEX_NAME = "Local\\AsusTufLaptopManagerMutex"
SHOW_EVENT_NAME = "Local\\AsusTufLaptopManagerShowEvent"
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
    """Apply dark mode, rounded corners, and subtle border styling on Windows 11."""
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
        # Subtle cyan-tinted slate border (COLORREF is 0x00BBGGRR)
        border = ctypes.c_int(0x003B2D22)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_BORDER_COLOR, ctypes.byref(border), ctypes.sizeof(border)
        )
        backdrop = ctypes.c_int(DWMSBT_TRANSIENTWINDOW)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(backdrop), ctypes.sizeof(backdrop)
        )
    except OSError:
        pass


def start_native_drag(hwnd: Optional[int]) -> None:
    """Begin native Win32 window drag so moving the frameless window feels fluid."""
    if not hwnd:
        return
    user32.ReleaseCapture()
    user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)


def focus_hwnd(hwnd: Optional[int]) -> None:
    """Restore and bring an existing window to foreground politely."""
    if not hwnd:
        return
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)
    user32.SetForegroundWindow(hwnd)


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
