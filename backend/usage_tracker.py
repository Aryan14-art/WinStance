"""SQLite-backed session history, screen time, video confirmation, and foreground app tracker."""

from __future__ import annotations

import csv
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import math
import msvcrt
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any, Callable, Optional

import psutil

from backend.config import get_data_dir
from backend.telemetry import query_system_process_names

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
version_dll = ctypes.windll.version
powrprof = ctypes.windll.powrprof

user32.GetThreadDesktop.restype = wintypes.HANDLE
user32.OpenInputDesktop.restype = wintypes.HANDLE
user32.GetProcessWindowStation.restype = wintypes.HANDLE

DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
IDLE_THRESHOLD_SECONDS = 300.0  # 5 minutes
FLUSH_INTERVAL_SECONDS = 10.0   # <= 10s max crash loss
VIDEO_ELIGIBLE_EXES: frozenset[str] = frozenset({"chrome.exe", "brave.exe"})

# XInput controller idle detection constants (Microsoft standard dead zones)
XINPUT_POLL_INTERVAL_SECONDS = 0.20  # 5 Hz (>= 4x/sec)
XINPUT_EMPTY_RESCAN_SECONDS = 5.0    # Probe empty slots only every few seconds
XINPUT_MAX_USERS = 4
XINPUT_ERROR_SUCCESS = 0
XINPUT_ERROR_DEVICE_NOT_CONNECTED = 1167
XINPUT_GAMEPAD_LEFT_THUMB_DEADZONE = 7849
XINPUT_GAMEPAD_RIGHT_THUMB_DEADZONE = 8689
XINPUT_GAMEPAD_TRIGGER_THRESHOLD = 30
XINPUT_STICK_MOVE_DELTA = 2500.0     # Excess movement beyond deadzone required to register
XINPUT_TRIGGER_MOVE_DELTA = 12       # Trigger delta beyond threshold 30 required to register

KNOWN_APP_NAMES: dict[str, str] = {
    "searchhost.exe": "Windows Search",
}

UNATTRIBUTED_EXE = "Unattributed"
UNATTRIBUTED_DISPLAY = "Unattributed"
UNATTRIBUTED_NOTE = "Time recorded while no app could be identified"
PROTECTED_APP_DISPLAY = "Protected app (name unavailable)"

# Exact timestamps of the three hidden-desktop tracker spans verified in usage.db
HIDDEN_DESKTOP_UNKNOWN_SPANS: tuple[tuple[int, int], ...] = (
    (1796740387, 1796746637),
    (1796758433, 1796758594),
    (1796760675, 1796761446),
)

SMTC_ALIASES: dict[str, tuple[str, ...]] = {
    "chrome.exe": ("chrome", "chrome.exe", "google.chrome"),
    "brave.exe": ("brave", "brave.exe", "bravesoftware.brave"),
    "msedge.exe": ("msedge", "msedge.exe", "microsoft.microsoftedge"),
}

# Power broadcast / display state Win32 constants
WM_POWERBROADCAST = 0x0218
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_APMRESUMESUSPEND = 0x0007
PBT_POWERSETTINGCHANGE = 0x8013
DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
HWND_MESSAGE = wintypes.HWND(-3)
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002

WNDPROC_TYPE = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


# {6FE69556-704A-47A0-8F24-C28D936FDA47}
GUID_CONSOLE_DISPLAY_STATE = GUID(
    0x6FE69556, 0x704A, 0x47A0, (ctypes.c_ubyte * 8)(0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47)
)
# {2B84C20E-AD23-4DDF-93DB-05FFBD7EFCA5}
GUID_SESSION_DISPLAY_STATUS = GUID(
    0x2B84C20E, 0xAD23, 0x4DDF, (ctypes.c_ubyte * 8)(0x93, 0xDB, 0x05, 0xFF, 0xBD, 0x7E, 0xFC, 0xA5)
)


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", GUID),
        ("DataLength", wintypes.DWORD),
        ("Data", ctypes.c_ubyte * 1),
    ]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC_TYPE),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def get_idle_seconds() -> float:
    """Return seconds elapsed since the last keyboard or mouse input."""
    lii = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    elapsed_ms = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def _get_user_object_name(handle: Optional[int]) -> Optional[str]:
    """Return UOI_NAME for a Win32 desktop or window station handle."""
    if not handle:
        return None
    buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD(0)
    ok = user32.GetUserObjectInformationW(
        handle, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
    )
    if not ok:
        return None
    return buf.value or None


def can_see_active_input_desktop() -> bool:
    """Return True only when this thread runs on the active WinSta0 input desktop."""
    h_ws = user32.GetProcessWindowStation()
    ws_name = _get_user_object_name(h_ws)
    if not ws_name or ws_name.lower() != "winsta0":
        return False

    h_thread = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    thread_name = _get_user_object_name(h_thread)
    if not thread_name:
        return False

    h_input = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if h_input:
        try:
            input_name = _get_user_object_name(h_input)
        finally:
            user32.CloseDesktop(h_input)
        return bool(input_name and input_name.lower() == thread_name.lower())

    # OpenInputDesktop fails under UAC/Winlogon lock screen on the real WinSta0\Default desktop;
    # keep lock handling distinct from hidden/alternate desktops like exebox-*.
    return thread_name.lower() == "default"


def is_workstation_locked() -> bool:
    """Return True when the active desktop cannot be opened (lock screen / UAC)."""
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not hdesk:
        return True
    try:
        input_name = _get_user_object_name(hdesk)
        h_thread = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        thread_name = _get_user_object_name(h_thread)
    finally:
        user32.CloseDesktop(hdesk)
    if input_name and thread_name and input_name.lower() != thread_name.lower():
        return True
    return False


def detect_sleep_gap(dt_mono: float, dt_wall: float) -> bool:
    """Return True when monotonic or wall-clock delta indicates system sleep/hibernation."""
    return dt_mono > 5.0 or abs(dt_wall - dt_mono) > 5.0


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", wintypes.WORD),
        ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte),
        ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short),
        ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [
        ("dwPacketNumber", wintypes.DWORD),
        ("Gamepad", XINPUT_GAMEPAD),
    ]


@dataclass(frozen=True)
class ControllerSnapshot:
    """Minimal raw XInput controller reading for transient delta comparison."""

    buttons: int
    left_trigger: int
    right_trigger: int
    lx: int
    ly: int
    rx: int
    ry: int


@dataclass
class _ControllerSlotAnchor:
    buttons: int
    lt: int
    rt: int
    l_stick: tuple[float, float]
    r_stick: tuple[float, float]


def _normalize_stick(x: int, y: int, deadzone: int) -> tuple[float, float]:
    """Return deadzone-subtracted 2D vector; (0, 0) anywhere inside Microsoft deadzone."""
    mag = math.hypot(x, y)
    if mag <= deadzone or mag == 0.0:
        return (0.0, 0.0)
    excess = mag - deadzone
    return ((x / mag) * excess, (y / mag) * excess)


def _normalize_trigger(val: int) -> int:
    """Return excess trigger value above Microsoft threshold (<=30 -> 0)."""
    return (val - XINPUT_GAMEPAD_TRIGGER_THRESHOLD) if val > XINPUT_GAMEPAD_TRIGGER_THRESHOLD else 0


def _load_xinput_get_state() -> Optional[Callable[[int, Any], int]]:
    """Load XInputGetState from XInput1_4, XInput9_1_0, or XInput1_3 without installing packages."""
    for dll_name in ("xinput1_4", "xinput9_1_0", "xinput1_3"):
        try:
            dll = ctypes.WinDLL(dll_name)
            fn = dll.XInputGetState
            fn.argtypes = [wintypes.DWORD, ctypes.POINTER(XINPUT_STATE)]
            fn.restype = wintypes.DWORD
            return fn
        except OSError:
            continue
    return None


class XInputMonitor:
    """Detects genuine XInput controller activity while ignoring drift, stuck holds, and disconnects.

    Stores only the monotonic timestamp of the latest activity (never button masks or axis history).
    """

    def __init__(
        self,
        read_slot_fn: Optional[Callable[[int], Optional[ControllerSnapshot]]] = None,
        empty_rescan_sec: float = XINPUT_EMPTY_RESCAN_SECONDS,
    ) -> None:
        self._empty_rescan_sec = max(0.5, float(empty_rescan_sec))
        self._xinput_fn = None if read_slot_fn is not None else _load_xinput_get_state()
        self._read_slot_fn = read_slot_fn or self._default_read_slot
        self._state_buf = XINPUT_STATE()

        self._slots: dict[int, _ControllerSlotAnchor] = {}
        self._last_empty_scan_mono: float = -self._empty_rescan_sec
        self.last_activity_mono: Optional[float] = None

    @property
    def connected_count(self) -> int:
        return len(self._slots)

    def _default_read_slot(self, slot: int) -> Optional[ControllerSnapshot]:
        if self._xinput_fn is None:
            return None
        rc = self._xinput_fn(slot, ctypes.byref(self._state_buf))
        if rc != XINPUT_ERROR_SUCCESS:
            return None
        gp = self._state_buf.Gamepad
        return ControllerSnapshot(
            buttons=int(gp.wButtons),
            left_trigger=int(gp.bLeftTrigger),
            right_trigger=int(gp.bRightTrigger),
            lx=int(gp.sThumbLX),
            ly=int(gp.sThumbLY),
            rx=int(gp.sThumbRX),
            ry=int(gp.sThumbRY),
        )

    @staticmethod
    def _make_anchor(snap: ControllerSnapshot) -> _ControllerSlotAnchor:
        return _ControllerSlotAnchor(
            buttons=snap.buttons,
            lt=_normalize_trigger(snap.left_trigger),
            rt=_normalize_trigger(snap.right_trigger),
            l_stick=_normalize_stick(snap.lx, snap.ly, XINPUT_GAMEPAD_LEFT_THUMB_DEADZONE),
            r_stick=_normalize_stick(snap.rx, snap.ry, XINPUT_GAMEPAD_RIGHT_THUMB_DEADZONE),
        )

    @staticmethod
    def _check_axis_move(
        cur_vec: tuple[float, float], anchor_vec: tuple[float, float]
    ) -> tuple[bool, tuple[float, float]]:
        if cur_vec == (0.0, 0.0):
            # Return inside deadzone quietly resets anchor without counting rim wobble as activity
            return False, (0.0, 0.0)
        if math.hypot(cur_vec[0] - anchor_vec[0], cur_vec[1] - anchor_vec[1]) >= XINPUT_STICK_MOVE_DELTA:
            return True, cur_vec
        return False, anchor_vec

    @staticmethod
    def _check_trigger_move(cur_val: int, anchor_val: int) -> tuple[bool, int]:
        if cur_val == 0:
            return False, 0
        if abs(cur_val - anchor_val) >= XINPUT_TRIGGER_MOVE_DELTA:
            return True, cur_val
        return False, anchor_val

    def _apply_snapshot(self, slot: int, snap: Optional[ControllerSnapshot]) -> bool:
        if snap is None:
            self._slots.pop(slot, None)
            return False

        anchor = self._slots.get(slot)
        if anchor is None:
            # First observation of a newly connected slot sets baseline only (untouched/stuck connect = idle)
            self._slots[slot] = self._make_anchor(snap)
            return False

        active = False
        if snap.buttons != anchor.buttons:
            active = True
            anchor.buttons = snap.buttons

        lt_act, anchor.lt = self._check_trigger_move(_normalize_trigger(snap.left_trigger), anchor.lt)
        rt_act, anchor.rt = self._check_trigger_move(_normalize_trigger(snap.right_trigger), anchor.rt)
        ls_act, anchor.l_stick = self._check_axis_move(
            _normalize_stick(snap.lx, snap.ly, XINPUT_GAMEPAD_LEFT_THUMB_DEADZONE), anchor.l_stick
        )
        rs_act, anchor.r_stick = self._check_axis_move(
            _normalize_stick(snap.rx, snap.ry, XINPUT_GAMEPAD_RIGHT_THUMB_DEADZONE), anchor.r_stick
        )
        return active or lt_act or rt_act or ls_act or rs_act

    def poll(self, now_mono: float) -> bool:
        """Poll connected controller slots (and probe empty slots only every few seconds)."""
        scan_empty = (now_mono - self._last_empty_scan_mono) >= self._empty_rescan_sec
        if scan_empty:
            self._last_empty_scan_mono = now_mono
            slots_to_check = range(XINPUT_MAX_USERS)
        else:
            slots_to_check = tuple(self._slots.keys())

        any_active = False
        for slot in slots_to_check:
            snap = self._read_slot_fn(slot)
            if self._apply_snapshot(slot, snap):
                any_active = True

        if any_active:
            self.last_activity_mono = now_mono
        return any_active

    def effective_idle_seconds(self, kb_mouse_idle_sec: float, now_mono: float) -> float:
        """Return idle time from max(Windows last input, controller last activity)."""
        if self.last_activity_mono is None:
            return kb_mouse_idle_sec
        ctrl_idle = max(0.0, now_mono - self.last_activity_mono)
        return min(kb_mouse_idle_sec, ctrl_idle)


def read_display_required() -> tuple[bool, int, bool]:
    """Read Windows SystemExecutionState ES_DISPLAY_REQUIRED via CallNtPowerInformation(16).

    Returns (ok, rc, display_required).
    """
    state = wintypes.ULONG(0)
    rc = int(powrprof.CallNtPowerInformation(16, None, 0, ctypes.byref(state), ctypes.sizeof(state)))
    if rc != 0:
        return False, rc, False
    return True, 0, bool(state.value & 0x00000002)


def fg_matches_smtc(fg_exe: Optional[str], source_app_id: str) -> bool:
    """Match an SMTC SourceAppUserModelId to the foreground executable (never reads titles)."""
    if not fg_exe or not source_app_id:
        return False
    fg_low = fg_exe.lower()
    fg_stem = fg_low[:-4] if fg_low.endswith(".exe") else fg_low
    sid = source_app_id.lower()
    sid_no_exe = sid[:-4] if sid.endswith(".exe") else sid

    if sid in (fg_low, fg_stem) or sid_no_exe == fg_stem:
        return True
    for alias in SMTC_ALIASES.get(fg_low, ()):
        if sid == alias or alias in sid:
            return True
    return False


def _read_exe_display_name(exe_path: str, exe_name: str) -> str:
    """Read known override or PE FileDescription/ProductName (never window titles)."""
    known = KNOWN_APP_NAMES.get(exe_name.lower())
    if known:
        return known
    if exe_name == UNATTRIBUTED_EXE:
        return UNATTRIBUTED_DISPLAY
    if exe_name == "Unknown":
        return PROTECTED_APP_DISPLAY

    fallback = Path(exe_name).stem.replace("_", " ").strip() or exe_name
    if not exe_path:
        return fallback

    try:
        size = version_dll.GetFileVersionInfoSizeW(exe_path, None)
        if not size:
            return fallback
        buf = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(exe_path, 0, size, buf):
            return fallback

        ptr = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version_dll.VerQueryValueW(
            buf, r"\VarFileInfo\Translation", ctypes.byref(ptr), ctypes.byref(length)
        ) or length.value < 4:
            return fallback

        lang, cp = ctypes.cast(ptr, ctypes.POINTER(wintypes.WORD * 2)).contents
        for field in ("FileDescription", "ProductName"):
            sub = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{field}"
            p_val = ctypes.c_void_p()
            l_val = wintypes.UINT()
            if version_dll.VerQueryValueW(buf, sub, ctypes.byref(p_val), ctypes.byref(l_val)) and l_val.value:
                text = ctypes.wstring_at(p_val.value).strip()
                if text:
                    return text
    except Exception:
        pass
    return fallback


def _resolve_uwp_child_pids(parent_hwnd: int, parent_pid: int) -> list[int]:
    """Collect distinct child window PIDs hosted by an ApplicationFrameHost.exe window."""
    pids: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(child_hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(pid))
        if pid.value and pid.value != parent_pid and pid.value not in pids:
            pids.append(pid.value)
        return True

    user32.EnumChildWindows(parent_hwnd, enum_proc(callback), 0)
    return pids


class InProcessSmtcReader:
    """In-process WinRT SMTC session reader via pythonnet (zero PowerShell, zero media titles)."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._req_method: Any = None
        self._as_task_generic: Any = None
        self._runtime_ready = False
        self._init_attempted = False
        self._last_fail_mono = -60.0
        self._last_error: Optional[str] = None
        self._logged_success = False
        self._logged_first_poll = False

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    @property
    def ready(self) -> bool:
        return self._runtime_ready and self._last_error is None

    def _init_runtime(self) -> bool:
        try:
            try:
                ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
            except Exception:
                pass

            import clr

            clr.AddReference("System.Runtime.WindowsRuntime")
            import System

            t_mgr = System.Type.GetType(
                "Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, "
                "Windows.Media.Control, ContentType=WindowsRuntime"
            )
            if t_mgr is None:
                raise RuntimeError("WinRT GlobalSystemMediaTransportControlsSessionManager type not found")

            t_ext = clr.GetClrType(System.WindowsRuntimeSystemExtensions)
            as_task_candidates = [
                m
                for m in t_ext.GetMethods()
                if m.Name == "AsTask"
                and m.GetParameters().Length == 1
                and m.GetParameters()[0].ParameterType.Name.startswith("IAsyncOperation")
            ]
            if not as_task_candidates:
                raise RuntimeError("WindowsRuntimeSystemExtensions.AsTask not found")

            self._req_method = t_mgr.GetMethod("RequestAsync")
            self._as_task_generic = as_task_candidates[0].MakeGenericMethod(t_mgr)
            self._runtime_ready = True
            self._last_error = None
            if not self._logged_success:
                self._logger.info("In-process WinRT SMTC reader initialized successfully.")
                self._logged_success = True
            return True
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}".strip()
            if err_msg != self._last_error:
                self._logger.warning("SMTC initialization failed: %s", err_msg)
            self._last_error = err_msg
            self._runtime_ready = False
            return False

    def _request_manager(self) -> Any:
        """Request a fresh SMTC manager snapshot (avoids stale SessionsChanged cache on unpumped threads)."""
        op = self._req_method.Invoke(None, None)
        mgr = self._as_task_generic.Invoke(None, [op]).GetAwaiter().GetResult()
        if mgr is None:
            raise RuntimeError("SMTC RequestAsync returned None")
        return mgr

    def read_sessions(self, *, locked: bool = False) -> tuple[tuple[str, str], ...]:
        """Return tuple of (SourceAppUserModelId, PlaybackStatus) pairs."""
        now_mono = time.monotonic()
        if locked:
            return ()
        if not self._runtime_ready:
            if self._init_attempted and (now_mono - self._last_fail_mono) < 5.0:
                return ()
            self._init_attempted = True
            if not self._init_runtime():
                self._last_fail_mono = now_mono
                return ()
        elif self._last_error and (now_mono - self._last_fail_mono) < 5.0:
            return ()

        try:
            mgr = self._request_manager()
            sessions = mgr.GetSessions()
            out: list[tuple[str, str]] = []
            if hasattr(sessions, "Count"):
                for idx in range(int(sessions.Count)):
                    sess = sessions[idx]
                    pb = sess.GetPlaybackInfo()
                    app_id = str(sess.SourceAppUserModelId or "")
                    status = str(pb.PlaybackStatus or "")
                    if app_id:
                        out.append((app_id, status))
            else:
                for sess in sessions:
                    pb = sess.GetPlaybackInfo()
                    app_id = str(sess.SourceAppUserModelId or "")
                    status = str(pb.PlaybackStatus or "")
                    if app_id:
                        out.append((app_id, status))
            self._last_error = None
            if not self._logged_first_poll:
                self._logger.info("SMTC poll active (sessions=%d).", len(out))
                self._logged_first_poll = True
            return tuple(out)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}".strip()
            if err_msg != self._last_error:
                self._logger.warning("SMTC poll failed: %s", err_msg)
            self._last_error = err_msg
            self._last_fail_mono = now_mono
            return ()


class _DisplayPowerWatcher:
    """Hidden message-only window listening for Windows display off/on and suspend events."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._screen_off = False
        self._sleep_event_pending = False
        self._hwnd: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._reg_handles: list[int] = []
        self._wndproc_ref: Any = None

    @property
    def screen_off(self) -> bool:
        with self._lock:
            return self._screen_off

    def pop_sleep_event(self) -> bool:
        with self._lock:
            val = self._sleep_event_pending
            self._sleep_event_pending = False
            return val

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run_pump, daemon=True, name="DisplayPowerWatcher"
        )
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _handle_msg(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_POWERBROADCAST:
            if wparam == PBT_POWERSETTINGCHANGE and lparam:
                try:
                    setting = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
                    if setting.DataLength >= 1:
                        state_val = int(setting.Data[0])
                        with self._lock:
                            # 0 = display off, 1 = on, 2 = dimmed
                            self._screen_off = (state_val == 0)
                except Exception as exc:
                    self._logger.warning("Failed parsing PBT_POWERSETTINGCHANGE: %s", exc)
            elif wparam == PBT_APMSUSPEND:
                with self._lock:
                    self._sleep_event_pending = True
            return 1
        if msg == WM_CLOSE:
            for h in self._reg_handles:
                try:
                    user32.UnregisterPowerSettingNotification(h)
                except Exception:
                    pass
            self._reg_handles.clear()
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _run_pump(self) -> None:
        cls_name = f"LaptopMgrPowerWatcher_{os.getpid()}_{threading.get_ident()}"
        hinst = kernel32.GetModuleHandleW(None)
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

        self._wndproc_ref = WNDPROC_TYPE(self._handle_msg)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = cls_name

        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            self._logger.warning("DisplayPowerWatcher RegisterClassW failed: err=%d", kernel32.GetLastError())
            self._ready.set()
            return

        hwnd = user32.CreateWindowExW(
            0, cls_name, cls_name, 0, 0, 0, 0, 0, HWND_MESSAGE, None, hinst, None
        )
        self._hwnd = hwnd
        if not hwnd:
            self._logger.warning("DisplayPowerWatcher CreateWindowExW failed: err=%d", kernel32.GetLastError())
            self._ready.set()
            return

        user32.RegisterPowerSettingNotification.restype = ctypes.c_void_p
        h1 = user32.RegisterPowerSettingNotification(
            hwnd, ctypes.byref(GUID_CONSOLE_DISPLAY_STATE), DEVICE_NOTIFY_WINDOW_HANDLE
        )
        h2 = user32.RegisterPowerSettingNotification(
            hwnd, ctypes.byref(GUID_SESSION_DISPLAY_STATUS), DEVICE_NOTIFY_WINDOW_HANDLE
        )
        for h in (h1, h2):
            if h:
                self._reg_handles.append(h)

        if self._reg_handles:
            self._logger.info("Registered Win32 display power notifications (%d handles).", len(self._reg_handles))
        else:
            self._logger.warning("Failed to register display power notifications: err=%d", kernel32.GetLastError())

        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnregisterClassW(cls_name, hinst)


def _normalize_exe_and_display(exe_name: str, display_name: str, known_map: dict[str, str]) -> tuple[str, str]:
    """Normalize app executable names (including legacy main.py / LaptopManager.exe -> WinStance.exe)."""
    low = str(exe_name or "").lower()
    if low in ("main.py", "laptopmanager.exe", "winstance.exe"):
        return "WinStance.exe", "WinStance"
    if exe_name == UNATTRIBUTED_EXE:
        return UNATTRIBUTED_EXE, UNATTRIBUTED_DISPLAY
    if exe_name == "Unknown":
        return "Unknown", PROTECTED_APP_DISPLAY
    return exe_name, known_map.get(low, display_name)


class _SingleTrackerLock:
    """Per-database exclusive lock preventing two tracker instances on the same DB."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.lock_path = self.db_path.with_suffix(self.db_path.suffix + ".tracker.lock")
        self._fh: Optional[Any] = None
        self._mutex: Optional[int] = None
        digest = hashlib.sha256(str(self.db_path).lower().encode("utf-8")).hexdigest()[:16]
        self._mutex_name = f"Local\\LaptopManagerTrackerLock_{digest}"

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0)
            if self.lock_path.stat().st_size == 0:
                fh.write(b"1")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            fh.close()
            raise RuntimeError(f"Another tracker already holds lock for {self.db_path}") from exc

        h_mutex = kernel32.CreateMutexW(None, False, self._mutex_name)
        last_err = kernel32.GetLastError()
        if h_mutex and last_err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(h_mutex)
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            fh.close()
            raise RuntimeError(f"Another tracker mutex already active for {self.db_path}")

        self._fh = fh
        self._mutex = int(h_mutex) if h_mutex else None

    def release(self) -> None:
        if self._mutex:
            try:
                kernel32.CloseHandle(self._mutex)
            except OSError:
                pass
            self._mutex = None
        if self._fh is not None:
            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


@dataclass
class TrackerDiagnostics:
    smtc_ok: bool = False
    smtc_error: Optional[str] = None
    display_req_ok: bool = False
    display_req_error: Optional[str] = None


class UsageTracker:
    """Tracks foreground sessions, confirmed video playback, and daily/hourly totals."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        seed_boot_uptime: bool = False,
        clock_fn: Optional[Callable[[], tuple[float, float]]] = None,
        enable_file_log: bool = True,
        enforce_single_tracker_lock: bool = True,
        controller_monitor: Optional[XInputMonitor] = None,
        desktop_visible_fn: Optional[Callable[[], bool]] = None,
        idle_threshold_min: int = 5,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else (get_data_dir() / "usage.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock_fn = clock_fn or (lambda: (time.monotonic(), time.time()))
        self._idle_threshold_sec: float = float(max(1, min(60, int(idle_threshold_min))) * 60)
        self._desktop_visible_fn: Callable[[], bool] = (
            desktop_visible_fn or can_see_active_input_desktop
        )
        self._enforce_lock = enforce_single_tracker_lock
        self._tracker_lock: Optional[_SingleTrackerLock] = None
        if enforce_single_tracker_lock:
            self._tracker_lock = _SingleTrackerLock(self.db_path)
            self._tracker_lock.acquire()

        self._logger, self._log_handler = self._build_logger(enable_file_log)
        self.diagnostics = TrackerDiagnostics()

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stopped: bool = False
        self._thread: Optional[threading.Thread] = None

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._init_or_migrate_schema()

        self._display_name_cache: dict[str, str] = {}
        self._smtc_reader: Optional[InProcessSmtcReader] = None
        self._power_watcher: Optional[_DisplayPowerWatcher] = None
        self._controller_monitor: XInputMonitor = controller_monitor or XInputMonitor()
        self._logged_disp_ok = False
        self._logged_disp_err = False
        self._logged_hidden_desktop = False

        now_mono, now_wall = self._clock_fn()
        self._span_id: Optional[int] = None
        self._prev_mono: Optional[float] = None
        self._prev_wall: Optional[float] = None
        self._prev_idle_sec: float = 0.0

        self._idle_anchor_mono: float = now_mono
        self._idle_anchor_wall: float = now_wall
        self._rolled_back_for_stretch: bool = False
        self._last_was_video: bool = False
        self._carry_mono: float = 0.0
        self._cursor_end_sec: Optional[int] = None
        self._last_counted_mono: Optional[float] = None

        # Pending increments flushed <= every 10s
        self._pending_sessions: list[dict[str, Any]] = []
        self._pending_uptime_by_day: dict[str, float] = {}
        self._last_flush_mono: float = now_mono

        # Compat tracking for legacy direct record_tick() callers
        self._legacy_day: str = date.fromtimestamp(now_wall).isoformat()

        if seed_boot_uptime:
            # Never synthesize closed-gap sessions or uptime retroactively unless explicitly requested.
            pass

    def _build_logger(self, enable_file_log: bool) -> tuple[logging.Logger, Optional[logging.Handler]]:
        logger = logging.getLogger(f"LaptopManager.UsageTracker.{id(self)}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler: Optional[logging.Handler] = None
        if enable_file_log:
            try:
                log_dir = self.db_path.parent / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    str(log_dir / "tracker.log"),
                    maxBytes=512 * 1024,
                    backupCount=2,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
                logger.addHandler(handler)
            except OSError:
                handler = None
        return logger, handler

    def _init_or_migrate_schema(self) -> None:
        _, now_wall = self._clock_fn()
        today_str = datetime.fromtimestamp(now_wall).date().isoformat()
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_usage (
                    date TEXT PRIMARY KEY,
                    active_seconds REAL NOT NULL DEFAULT 0,
                    uptime_seconds REAL NOT NULL DEFAULT 0,
                    quality TEXT NOT NULL DEFAULT '',
                    hourly_partial INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(daily_usage)").fetchall()
            }
            if "quality" not in cols:
                self._conn.execute("ALTER TABLE daily_usage ADD COLUMN quality TEXT NOT NULL DEFAULT ''")
            if "hourly_partial" not in cols:
                self._conn.execute(
                    "ALTER TABLE daily_usage ADD COLUMN hourly_partial INTEGER NOT NULL DEFAULT 0"
                )

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_usage (
                    date TEXT NOT NULL,
                    exe_name TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    seconds REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (date, exe_name)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    hour INTEGER NOT NULL,
                    exe_name TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    session_type TEXT NOT NULL CHECK(session_type IN ('active', 'video')),
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    duration_sec INTEGER NOT NULL CHECK(duration_sec > 0)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_sessions_date_hour ON usage_sessions(date, hour)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_sessions_date_exe ON usage_sessions(date, exe_name)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_sessions_type_end ON usage_sessions(session_type, end_ts)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracker_spans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    end_reason TEXT NOT NULL DEFAULT 'running'
                )
                """
            )

            # First Phase 3A-2 upgrade check: mark existing pre-upgrade dates as hourly_partial=1
            existing_meta = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'phase3a2_upgraded_at'"
            ).fetchone()
            if existing_meta is None:
                # Any pre-existing daily_usage row with data had no hourly/session breakdown.
                # Keep Dec 5/6 quality='at_least' and Dec 8 pre-upgrade totals completely untouched!
                self._conn.execute(
                    """
                    UPDATE daily_usage
                    SET hourly_partial = 1
                    WHERE active_seconds > 0 OR uptime_seconds > 0
                    """
                )
                self._conn.execute(
                    "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                    ("phase3a2_upgraded_at", str(int(now_wall))),
                )
                self._conn.execute(
                    "INSERT INTO schema_meta (key, value) VALUES (?, ?)",
                    ("phase3a2_upgrade_day", today_str),
                )

            # Close any unclosed span left behind by an earlier crash
            self._conn.execute(
                "UPDATE tracker_spans SET end_reason = 'crash_recovered' WHERE end_reason = 'running'"
            )

            # One-time idempotent migration: rename hidden-desktop Unknown sessions to reserved 'Unattributed'
            migrate_hidden_desktop_unattributed(self._conn)

    def _open_span_locked(self, now_wall: float) -> None:
        ts = int(now_wall)
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO tracker_spans (start_ts, end_ts, end_reason) VALUES (?, ?, 'running')",
                (ts, ts),
            )
            self._span_id = int(cur.lastrowid)

    def _close_span_locked(self, end_ts: int, reason: str) -> None:
        if self._span_id is None:
            return
        with self._conn:
            self._conn.execute(
                """
                UPDATE tracker_spans
                SET end_ts = MAX(end_ts, ?), end_reason = ?
                WHERE id = ?
                """,
                (end_ts, reason, self._span_id),
            )
        self._span_id = None

    def resolve_app_identity(
        self,
        pid: int,
        exe_name: str,
        exe_path: str,
        own_pid: Optional[int] = None,
    ) -> tuple[str, str]:
        """Resolve (storage_exe_name, display_name), distinguishing only this app's own PID."""
        if exe_name == UNATTRIBUTED_EXE:
            return UNATTRIBUTED_EXE, UNATTRIBUTED_DISPLAY
        if exe_name == "Unknown":
            return "Unknown", PROTECTED_APP_DISPLAY
        current_pid = os.getpid() if own_pid is None else own_pid
        if pid == current_pid:
            return "WinStance.exe", "WinStance"

        known = KNOWN_APP_NAMES.get(exe_name.lower())
        if known:
            return exe_name, known

        cache_key = exe_path or exe_name
        display_name = self._display_name_cache.get(cache_key)
        if display_name is None:
            display_name = _read_exe_display_name(exe_path, exe_name)
            self._display_name_cache[cache_key] = display_name
        return exe_name, display_name

    @staticmethod
    def _lookup_process_exe_by_pid(pid: int) -> Optional[str]:
        """Look up an executable filename by PID via NtQuerySystemInformation (no admin needed)."""
        if pid <= 0:
            return None
        proc_names = query_system_process_names()
        return proc_names.get(pid) or None

    def _get_foreground_app_info(self) -> tuple[Optional[str], Optional[str], bool]:
        """Return (exe_name, display_name, minimized); falls back to telemetry process list before 'Unknown'."""
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None, None, False

        minimized = bool(user32.IsIconic(hwnd))
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return "Unknown", PROTECTED_APP_DISPLAY, minimized

        target_pid = pid.value
        exe_name: Optional[str] = None
        proc: Optional[psutil.Process] = None
        try:
            proc = psutil.Process(target_pid)
            exe_name = proc.name()
        except psutil.AccessDenied:
            exe_name = self._lookup_process_exe_by_pid(target_pid)
            if exe_name:
                ex, disp = self.resolve_app_identity(target_pid, exe_name, "")
                return ex, disp, minimized
            return "Unknown", PROTECTED_APP_DISPLAY, minimized
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return None, None, minimized

        if exe_name and exe_name.lower() == "applicationframehost.exe":
            for child_pid in _resolve_uwp_child_pids(hwnd, target_pid):
                try:
                    cproc = psutil.Process(child_pid)
                    cname = cproc.name()
                    if cname and cname.lower() != "applicationframehost.exe":
                        cpath = cproc.exe()
                        ex, disp = self.resolve_app_identity(child_pid, cname, cpath)
                        return ex, disp, minimized
                except psutil.AccessDenied:
                    child_fb = self._lookup_process_exe_by_pid(child_pid)
                    if child_fb and child_fb.lower() != "applicationframehost.exe":
                        ex, disp = self.resolve_app_identity(child_pid, child_fb, "")
                        return ex, disp, minimized
                    continue
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    continue
            return "Unknown", PROTECTED_APP_DISPLAY, minimized

        exe_path = ""
        try:
            exe_path = proc.exe() if proc is not None else ""
        except psutil.AccessDenied:
            if not exe_name:
                exe_name = self._lookup_process_exe_by_pid(target_pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return None, None, minimized

        if not exe_name:
            exe_name = self._lookup_process_exe_by_pid(target_pid)
        if not exe_name:
            return "Unknown", PROTECTED_APP_DISPLAY, minimized

        ex, disp = self.resolve_app_identity(target_pid, exe_name, exe_path)
        return ex, disp, minimized

    def _append_session_chunk(
        self,
        day_str: str,
        hour_int: int,
        exe_name: str,
        display_name: str,
        session_type: str,
        start_ts: int,
        end_ts: int,
        dur: int,
    ) -> None:
        if dur <= 0:
            return
        if self._pending_sessions:
            last = self._pending_sessions[-1]
            if (
                last["date"] == day_str
                and last["hour"] == hour_int
                and last["exe_name"] == exe_name
                and last["session_type"] == session_type
                and last["end_ts"] == start_ts
            ):
                last["end_ts"] = end_ts
                last["duration_sec"] += dur
                return
        self._pending_sessions.append(
            {
                "date": day_str,
                "hour": hour_int,
                "exe_name": exe_name,
                "display_name": display_name,
                "session_type": session_type,
                "start_ts": start_ts,
                "end_ts": end_ts,
                "duration_sec": dur,
            }
        )

    def _emit_counted_seconds(
        self,
        now_mono: float,
        now_wall: float,
        dt_mono: float,
        exe_name: str,
        display_name: str,
        session_type: str,
    ) -> None:
        if dt_mono <= 0:
            return
        self._carry_mono += dt_mono
        whole_secs = int(self._carry_mono)
        if whole_secs <= 0:
            return
        self._carry_mono -= whole_secs

        approx_start = int(round(now_wall)) - whole_secs
        contiguous = (
            self._cursor_end_sec is not None
            and self._last_counted_mono is not None
            and (now_mono - self._last_counted_mono) <= 2.5
            and abs(self._cursor_end_sec - approx_start) <= 2
        )
        seg_start = self._cursor_end_sec if contiguous else approx_start
        assert seg_start is not None
        seg_end = seg_start + whole_secs
        self._cursor_end_sec = seg_end
        self._last_counted_mono = now_mono

        cur = seg_start
        while cur < seg_end:
            dt_local = datetime.fromtimestamp(cur)
            next_hour = dt_local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            chunk_end = min(seg_end, int(next_hour.timestamp()))
            dur = chunk_end - cur
            if dur > 0:
                self._append_session_chunk(
                    dt_local.date().isoformat(),
                    dt_local.hour,
                    exe_name,
                    display_name,
                    session_type,
                    cur,
                    chunk_end,
                    dur,
                )
            cur = chunk_end

    def _flush_locked(self, now_mono: Optional[float] = None, now_wall: Optional[float] = None) -> None:
        """Persist buffered sessions, daily/app increments, and span heartbeat (caller holds self._lock)."""
        if now_mono is None or now_wall is None:
            now_mono, now_wall = self._clock_fn()

        if not self._pending_sessions and not self._pending_uptime_by_day:
            if self._span_id is not None:
                with self._conn:
                    self._conn.execute(
                        "UPDATE tracker_spans SET end_ts = MAX(end_ts, ?) WHERE id = ?",
                        (int(now_wall), self._span_id),
                    )
            self._last_flush_mono = now_mono
            return

        day_active_inc: dict[str, int] = {}
        app_inc: dict[tuple[str, str, str], int] = {}
        for chunk in self._pending_sessions:
            d = chunk["date"]
            dur = int(chunk["duration_sec"])
            day_active_inc[d] = day_active_inc.get(d, 0) + dur
            key = (d, chunk["exe_name"], chunk["display_name"])
            app_inc[key] = app_inc.get(key, 0) + dur

        all_days = set(day_active_inc.keys()) | set(self._pending_uptime_by_day.keys())

        with self._conn:
            for d in all_days:
                a_inc = float(day_active_inc.get(d, 0))
                u_inc = float(self._pending_uptime_by_day.get(d, 0.0))
                self._conn.execute(
                    """
                    INSERT INTO daily_usage (date, active_seconds, uptime_seconds)
                    VALUES (?, ?, ?)
                    ON CONFLICT(date) DO UPDATE SET
                        active_seconds = active_seconds + excluded.active_seconds,
                        uptime_seconds = uptime_seconds + excluded.uptime_seconds
                    """,
                    (d, a_inc, u_inc),
                )

            for (d, exe_name, display_name), dur in app_inc.items():
                self._conn.execute(
                    """
                    INSERT INTO app_usage (date, exe_name, display_name, seconds)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(date, exe_name) DO UPDATE SET
                        display_name = excluded.display_name,
                        seconds = seconds + excluded.seconds
                    """,
                    (d, exe_name, display_name, float(dur)),
                )

            for chunk in self._pending_sessions:
                prev_row = self._conn.execute(
                    """
                    SELECT id, end_ts FROM usage_sessions
                    WHERE date = ? AND hour = ? AND exe_name = ? AND session_type = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (chunk["date"], chunk["hour"], chunk["exe_name"], chunk["session_type"]),
                ).fetchone()
                if prev_row and int(prev_row[1]) == int(chunk["start_ts"]):
                    self._conn.execute(
                        """
                        UPDATE usage_sessions
                        SET end_ts = ?, duration_sec = duration_sec + ?, display_name = ?
                        WHERE id = ?
                        """,
                        (chunk["end_ts"], chunk["duration_sec"], chunk["display_name"], prev_row[0]),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO usage_sessions
                            (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            chunk["date"],
                            chunk["hour"],
                            chunk["exe_name"],
                            chunk["display_name"],
                            chunk["session_type"],
                            chunk["start_ts"],
                            chunk["end_ts"],
                            chunk["duration_sec"],
                        ),
                    )

            if self._span_id is not None:
                self._conn.execute(
                    "UPDATE tracker_spans SET end_ts = MAX(end_ts, ?) WHERE id = ?",
                    (int(now_wall), self._span_id),
                )

        self._pending_sessions.clear()
        self._pending_uptime_by_day.clear()
        self._last_flush_mono = now_mono

    def _rollback_active_since_locked(self, cutoff_wall: float, now_mono: float, now_wall: float) -> int:
        """Remove active (non-video) time at or after cutoff_wall back to last input / video stop."""
        cutoff_ts = int(round(cutoff_wall))
        # Flush any buffered sessions first so rollback operates cleanly in one DB transaction
        self._flush_locked(now_mono=now_mono, now_wall=now_wall)

        rows = self._conn.execute(
            """
            SELECT id, date, exe_name, start_ts, end_ts, duration_sec
            FROM usage_sessions
            WHERE session_type = 'active' AND end_ts > ?
            ORDER BY id ASC
            """,
            (cutoff_ts,),
        ).fetchall()

        if not rows:
            return 0

        removed_total = 0
        removed_by_day: dict[str, int] = {}
        removed_by_app: dict[tuple[str, str], int] = {}

        with self._conn:
            for row_id, d, exe_name, start_ts, end_ts, dur in rows:
                s_i, e_i, dur_i = int(start_ts), int(end_ts), int(dur)
                if s_i >= cutoff_ts:
                    rm = dur_i
                    self._conn.execute("DELETE FROM usage_sessions WHERE id = ?", (row_id,))
                else:
                    new_dur = cutoff_ts - s_i
                    rm = dur_i - new_dur
                    if new_dur <= 0:
                        rm = dur_i
                        self._conn.execute("DELETE FROM usage_sessions WHERE id = ?", (row_id,))
                    else:
                        self._conn.execute(
                            "UPDATE usage_sessions SET end_ts = ?, duration_sec = ? WHERE id = ?",
                            (cutoff_ts, new_dur, row_id),
                        )
                if rm > 0:
                    removed_total += rm
                    removed_by_day[d] = removed_by_day.get(d, 0) + rm
                    removed_by_app[(d, exe_name)] = removed_by_app.get((d, exe_name), 0) + rm

            for d, rm in removed_by_day.items():
                self._conn.execute(
                    """
                    UPDATE daily_usage
                    SET active_seconds = MAX(0.0, active_seconds - ?)
                    WHERE date = ?
                    """,
                    (float(rm), d),
                )

            for (d, exe_name), rm in removed_by_app.items():
                self._conn.execute(
                    """
                    UPDATE app_usage
                    SET seconds = MAX(0.0, seconds - ?)
                    WHERE date = ? AND exe_name = ?
                    """,
                    (float(rm), d, exe_name),
                )
                self._conn.execute(
                    """
                    DELETE FROM app_usage
                    WHERE date = ? AND exe_name = ? AND seconds <= 0.0001
                      AND COALESCE((SELECT hourly_partial FROM daily_usage WHERE date = ?), 0) = 0
                    """,
                    (d, exe_name, d),
                )

        if self._cursor_end_sec is not None and self._cursor_end_sec > cutoff_ts:
            self._cursor_end_sec = cutoff_ts
        return removed_total

    def process_sample(
        self,
        *,
        now_mono: float,
        now_wall: float,
        idle_sec: float,
        locked: bool,
        screen_off: bool,
        display_required: bool,
        fg_exe: Optional[str],
        fg_display: Optional[str],
        fg_minimized: bool,
        smtc_sessions: tuple[tuple[str, str], ...],
        slept_override: Optional[bool] = None,
        desktop_visible: bool = True,
    ) -> dict[str, Any]:
        """Advance tracker state machine by one sample tick."""
        with self._lock:
            if not desktop_visible:
                # Tracker cannot see active input desktop: record nothing (no active, video, apps, uptime, or span)
                if self._span_id is not None:
                    self._flush_locked(now_mono=now_mono, now_wall=now_wall)
                    self._close_span_locked(int(now_wall), "hidden_desktop")
                self._prev_mono = now_mono
                self._prev_wall = now_wall
                self._prev_idle_sec = idle_sec
                self._idle_anchor_mono = now_mono
                self._idle_anchor_wall = now_wall
                self._rolled_back_for_stretch = False
                self._last_was_video = False
                self._carry_mono = 0.0
                self._cursor_end_sec = None
                self._last_counted_mono = None
                return {"state": "hidden_desktop", "session_type": None, "rolled_back": 0}

            if self._span_id is None:
                self._open_span_locked(now_wall)

            if self._prev_mono is None or self._prev_wall is None:
                self._prev_mono = now_mono
                self._prev_wall = now_wall
                self._idle_anchor_mono = now_mono - max(0.0, idle_sec)
                self._idle_anchor_wall = now_wall - max(0.0, idle_sec)
                self._prev_idle_sec = idle_sec
                return {"state": "primed", "session_type": None, "rolled_back": 0}

            dt_mono = max(0.0, now_mono - self._prev_mono)
            dt_wall = now_wall - self._prev_wall
            pre_sleep_wall = self._prev_wall
            self._prev_mono = now_mono
            self._prev_wall = now_wall

            slept = slept_override if slept_override is not None else detect_sleep_gap(dt_mono, dt_wall)
            if slept:
                self._flush_locked(now_mono=now_mono, now_wall=pre_sleep_wall)
                self._close_span_locked(int(pre_sleep_wall), "sleep")
                self._open_span_locked(now_wall)
                self._carry_mono = 0.0
                self._cursor_end_sec = None
                self._last_counted_mono = None

                rolled = 0
                elapsed_no_input = max(
                    now_mono - self._idle_anchor_mono,
                    now_wall - self._idle_anchor_wall,
                )
                if (
                    not self._last_was_video
                    and elapsed_no_input >= self._idle_threshold_sec
                    and not self._rolled_back_for_stretch
                ):
                    rolled = self._rollback_active_since_locked(
                        self._idle_anchor_wall, now_mono=now_mono, now_wall=now_wall
                    )
                    self._rolled_back_for_stretch = True

                if idle_sec < 5.0 or idle_sec < self._prev_idle_sec - 0.5:
                    self._idle_anchor_mono = now_mono - idle_sec
                    self._idle_anchor_wall = now_wall - idle_sec
                    self._rolled_back_for_stretch = False
                self._prev_idle_sec = idle_sec
                self._last_was_video = False
                return {"state": "sleep", "session_type": None, "rolled_back": rolled}

            # Check whether confirmed video is currently playing in foreground Chrome/Brave
            confirmed_video = (
                (not locked)
                and (not screen_off)
                and (not fg_minimized)
                and bool(display_required)
                and (fg_exe is not None)
                and (fg_exe.lower() in VIDEO_ELIGIBLE_EXES)
                and any(
                    fg_matches_smtc(fg_exe, app_id) and status == "Playing"
                    for app_id, status in smtc_sessions
                )
            )

            # Detect new keyboard/mouse input during this step (robust to small sleep jitter)
            has_new_input = (idle_sec + 0.25 < self._prev_idle_sec) or (
                dt_mono > 0 and (idle_sec + 0.5) < (self._prev_idle_sec + dt_mono)
            )
            rolled = 0

            if has_new_input:
                input_mono = now_mono - max(0.0, idle_sec)
                input_wall = now_wall - max(0.0, idle_sec)
                pre_input_elapsed = max(
                    input_mono - self._idle_anchor_mono,
                    input_wall - self._idle_anchor_wall,
                )
                if (
                    not self._last_was_video
                    and pre_input_elapsed >= self._idle_threshold_sec
                    and not self._rolled_back_for_stretch
                ):
                    rolled += self._rollback_active_since_locked(
                        self._idle_anchor_wall, now_mono=now_mono, now_wall=now_wall
                    )
                self._idle_anchor_mono = max(self._idle_anchor_mono, input_mono)
                self._idle_anchor_wall = max(self._idle_anchor_wall, input_wall)
                self._rolled_back_for_stretch = False

            self._prev_idle_sec = idle_sec

            if confirmed_video:
                self._idle_anchor_mono = max(self._idle_anchor_mono, now_mono)
                self._idle_anchor_wall = max(self._idle_anchor_wall, now_wall)
                self._rolled_back_for_stretch = False
                self._last_was_video = True
            elif self._last_was_video:
                # Idle stretch after video stops starts at video stop or last input, whichever is later
                stop_mono = max(now_mono - dt_mono, self._idle_anchor_mono)
                stop_wall = max(now_wall - dt_mono, self._idle_anchor_wall)
                self._idle_anchor_mono = stop_mono
                self._idle_anchor_wall = stop_wall
                self._rolled_back_for_stretch = False
                self._last_was_video = False

            day_now = datetime.fromtimestamp(now_wall).date().isoformat()
            self._pending_uptime_by_day[day_now] = (
                self._pending_uptime_by_day.get(day_now, 0.0) + dt_mono
            )

            no_input_elapsed = max(
                now_mono - self._idle_anchor_mono,
                now_wall - self._idle_anchor_wall,
            )

            counted_type: Optional[str] = None
            if confirmed_video:
                counted_type = "video"
                ex = fg_exe or "Unknown"
                disp = fg_display or ex
                self._emit_counted_seconds(now_mono, now_wall, dt_mono, ex, disp, "video")
            elif no_input_elapsed >= self._idle_threshold_sec:
                if not self._rolled_back_for_stretch:
                    rolled += self._rollback_active_since_locked(
                        self._idle_anchor_wall, now_mono=now_mono, now_wall=now_wall
                    )
                    self._rolled_back_for_stretch = True
                self._cursor_end_sec = None
                self._last_counted_mono = None
                self._carry_mono = 0.0
            elif locked or screen_off:
                # Locked and screen off never count; carry pauses without counting hidden time
                self._cursor_end_sec = None
                self._last_counted_mono = None
                self._carry_mono = 0.0
            else:
                counted_type = "active"
                ex = fg_exe or "Unknown"
                disp = fg_display or (PROTECTED_APP_DISPLAY if ex == "Unknown" else ex)
                self._emit_counted_seconds(now_mono, now_wall, dt_mono, ex, disp, "active")

            if (now_mono - self._last_flush_mono) >= FLUSH_INTERVAL_SECONDS:
                self._flush_locked(now_mono=now_mono, now_wall=now_wall)

            return {"state": counted_type or "excluded", "session_type": counted_type, "rolled_back": rolled}

    def record_tick(
        self,
        dt_seconds: float,
        idle_seconds: float,
        locked: bool,
        slept: bool,
        foreground_app: Optional[tuple[str, str]],
        today_str: Optional[str] = None,
        screen_off: bool = False,
        display_required: bool = False,
        smtc_sessions: tuple[tuple[str, str], ...] = (),
        fg_minimized: bool = False,
    ) -> dict[str, Any]:
        """Step the tracker deterministically for legacy/synthetic unit callers."""
        if dt_seconds <= 0:
            return {"state": "ignored", "session_type": None, "rolled_back": 0}

        if self._prev_mono is None or self._prev_wall is None:
            base_day = date.fromisoformat(today_str) if today_str else date.today()
            base_wall = datetime.combine(base_day, datetime.min.time()).timestamp() + 12 * 3600
            self.process_sample(
                now_mono=1000.0,
                now_wall=base_wall,
                idle_sec=idle_seconds,
                locked=locked,
                screen_off=screen_off,
                display_required=display_required,
                fg_exe=foreground_app[0] if foreground_app else None,
                fg_display=foreground_app[1] if foreground_app else None,
                fg_minimized=fg_minimized,
                smtc_sessions=smtc_sessions,
            )

        assert self._prev_mono is not None and self._prev_wall is not None
        next_mono = self._prev_mono + dt_seconds
        if today_str and today_str != self._legacy_day:
            next_day = date.fromisoformat(today_str)
            next_wall = max(
                self._prev_wall + dt_seconds,
                datetime.combine(next_day, datetime.min.time()).timestamp() + 1.0,
            )
            self._legacy_day = today_str
        else:
            next_wall = self._prev_wall + dt_seconds

        return self.process_sample(
            now_mono=next_mono,
            now_wall=next_wall,
            idle_sec=idle_seconds,
            locked=locked,
            screen_off=screen_off,
            display_required=display_required,
            fg_exe=foreground_app[0] if foreground_app else None,
            fg_display=foreground_app[1] if foreground_app else None,
            fg_minimized=fg_minimized,
            smtc_sessions=smtc_sessions,
            slept_override=slept,
        )

    def _step_run_loop(self, last_sample_mono: float) -> float:
        """Execute a single tracker polling tick and return updated last_sample_mono."""
        now_mono, now_wall = self._clock_fn()
        desktop_visible = self._desktop_visible_fn()
        if not desktop_visible:
            if not self._logged_hidden_desktop:
                self._logger.warning("Tracker cannot see active input desktop; recording paused.")
                self._logged_hidden_desktop = True
            if (now_mono - last_sample_mono) >= 1.0:
                last_sample_mono = now_mono
                self.process_sample(
                    now_mono=now_mono,
                    now_wall=now_wall,
                    idle_sec=0.0,
                    locked=True,
                    screen_off=False,
                    display_required=False,
                    fg_exe=None,
                    fg_display=None,
                    fg_minimized=False,
                    smtc_sessions=(),
                    desktop_visible=False,
                )
            return last_sample_mono
        self._logged_hidden_desktop = False

        locked = is_workstation_locked()
        screen_off = self._power_watcher.screen_off if self._power_watcher else False
        if not locked and not screen_off:
            self._controller_monitor.poll(now_mono)

        if (now_mono - last_sample_mono) < 1.0:
            return last_sample_mono
        last_sample_mono = now_mono

        kb_idle_sec = get_idle_seconds()
        idle_sec = self._controller_monitor.effective_idle_seconds(kb_idle_sec, now_mono)
        pwr_sleep = self._power_watcher.pop_sleep_event() if self._power_watcher else False

        disp_ok, disp_rc, disp_req = read_display_required()
        self.diagnostics.display_req_ok = disp_ok
        if disp_ok:
            self.diagnostics.display_req_error = None
            if not self._logged_disp_ok:
                self._logger.info("CallNtPowerInformation(16) display_required reader OK (val=%s).", disp_req)
                self._logged_disp_ok = True
        else:
            self.diagnostics.display_req_error = f"CallNtPowerInformation rc={disp_rc}"
            if not self._logged_disp_err:
                self._logger.error("CallNtPowerInformation(16) failed with rc=%d.", disp_rc)
                self._logged_disp_err = True

        smtc_sessions = self._smtc_reader.read_sessions(locked=locked) if self._smtc_reader else ()
        if self._smtc_reader:
            self.diagnostics.smtc_ok = self._smtc_reader.ready
            self.diagnostics.smtc_error = self._smtc_reader.last_error

        if locked or screen_off:
            fg_exe, fg_disp, fg_min = None, None, False
        else:
            fg_exe, fg_disp, fg_min = self._get_foreground_app_info()

        self.process_sample(
            now_mono=now_mono,
            now_wall=now_wall,
            idle_sec=idle_sec,
            locked=locked,
            screen_off=screen_off,
            display_required=disp_req,
            fg_exe=fg_exe,
            fg_display=fg_disp,
            fg_minimized=fg_min,
            smtc_sessions=smtc_sessions,
            slept_override=(True if pwr_sleep else None),
        )
        return last_sample_mono

    def _run_loop(self) -> None:
        try:
            self._smtc_reader = InProcessSmtcReader(self._logger)
            self._power_watcher = _DisplayPowerWatcher(self._logger)
            self._power_watcher.start()

            now_mono, now_wall = self._clock_fn()
            with self._lock:
                visible0 = self._desktop_visible_fn()
                if visible0:
                    self._open_span_locked(now_wall)
                else:
                    self._logger.warning("Tracker cannot see active input desktop; recording paused.")
                    self._logged_hidden_desktop = True
                self._prev_mono = now_mono
                self._prev_wall = now_wall
                idle0 = (
                    self._controller_monitor.effective_idle_seconds(get_idle_seconds(), now_mono)
                    if visible0
                    else 0.0
                )
                self._idle_anchor_mono = now_mono - idle0
                self._idle_anchor_wall = now_wall - idle0
                self._prev_idle_sec = idle0
        except Exception:
            self._logger.exception("Error initializing usage tracker loop; continuing safely.")
            now_mono, _ = self._clock_fn()

        last_sample_mono = now_mono
        while not self._stop_event.wait(XINPUT_POLL_INTERVAL_SECONDS):
            try:
                last_sample_mono = self._step_run_loop(last_sample_mono)
            except Exception:
                self._logger.exception("Unhandled error in usage tracker loop; continuing.")

    def start(self) -> None:
        """Start background 1s usage tracking thread."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="UsageTracker")
        self._thread.start()

    def stop(self) -> None:
        """Flush buffered usage metrics to SQLite, close span, and release locks cleanly."""
        if getattr(self, "_stopped", False):
            return
        self._stopped = True
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.5)
            self._thread = None
        if self._power_watcher is not None:
            self._power_watcher.stop()
            self._power_watcher = None

        _, now_wall = self._clock_fn()
        with self._lock:
            self._flush_locked(now_wall=now_wall)
            self._close_span_locked(int(now_wall), "stopped")
            self._conn.close()

        if self._log_handler is not None:
            self._logger.removeHandler(self._log_handler)
            try:
                self._log_handler.close()
            except Exception:
                pass
            self._log_handler = None

        if self._tracker_lock is not None:
            self._tracker_lock.release()
            self._tracker_lock = None

    def get_day_session_summary(self, day: date | str) -> dict[str, Any]:
        """Return exact session-backed day, app, and hourly totals plus partial status."""
        d_str = day.isoformat() if isinstance(day, date) else day
        with self._lock:
            self._flush_locked()
            day_total = int(
                self._conn.execute(
                    "SELECT COALESCE(SUM(duration_sec), 0) FROM usage_sessions WHERE date = ?",
                    (d_str,),
                ).fetchone()[0]
            )
            by_app = {
                row[0]: int(row[1])
                for row in self._conn.execute(
                    "SELECT exe_name, COALESCE(SUM(duration_sec), 0) FROM usage_sessions WHERE date = ? GROUP BY exe_name",
                    (d_str,),
                ).fetchall()
            }
            by_hour = {
                int(row[0]): int(row[1])
                for row in self._conn.execute(
                    "SELECT hour, COALESCE(SUM(duration_sec), 0) FROM usage_sessions WHERE date = ? GROUP BY hour",
                    (d_str,),
                ).fetchall()
            }
            by_type = {
                row[0]: int(row[1])
                for row in self._conn.execute(
                    "SELECT session_type, COALESCE(SUM(duration_sec), 0) FROM usage_sessions WHERE date = ? GROUP BY session_type",
                    (d_str,),
                ).fetchall()
            }
            daily_row = self._conn.execute(
                "SELECT active_seconds, uptime_seconds, quality, hourly_partial FROM daily_usage WHERE date = ?",
                (d_str,),
            ).fetchone()

        return {
            "date": d_str,
            "session_total_sec": day_total,
            "app_sum_sec": sum(by_app.values()),
            "hour_sum_sec": sum(by_hour.values()),
            "by_app": by_app,
            "by_hour": by_hour,
            "by_type": by_type,
            "hourly_partial": bool(daily_row[3]) if daily_row else False,
            "quality": str(daily_row[2] or "") if daily_row else "",
            "daily_active_sec": float(daily_row[0]) if daily_row else 0.0,
        }

    def _get_upgrade_meta_locked(self) -> tuple[Optional[str], Optional[int]]:
        rows = dict(
            self._conn.execute(
                "SELECT key, value FROM schema_meta WHERE key IN ('phase3a2_upgrade_day', 'phase3a2_upgraded_at')"
            ).fetchall()
        )
        u_day = rows.get("phase3a2_upgrade_day")
        u_ts_raw = rows.get("phase3a2_upgraded_at")
        u_ts = int(u_ts_raw) if u_ts_raw and u_ts_raw.isdigit() else None
        return u_day, u_ts

    def _classify_day_state(
        self,
        *,
        d_str: str,
        today_str: str,
        upgrade_day: Optional[str],
        daily_row: Optional[tuple[float, float, str, bool]],
        session_total_sec: int,
    ) -> dict[str, Any]:
        tracked = (daily_row is not None) or (session_total_sec > 0)
        is_today = d_str == today_str
        active_sec = float(daily_row[0]) if daily_row else float(session_total_sec)
        uptime_sec = float(daily_row[1]) if daily_row else float(session_total_sec)
        quality = str(daily_row[2] or "") if daily_row else ""
        hourly_partial = bool(daily_row[3]) if daily_row else False

        at_least = bool(tracked and (not is_today) and quality == "at_least")
        is_pre_upgrade = bool(
            tracked
            and (session_total_sec == 0)
            and (
                (upgrade_day is not None and d_str < upgrade_day)
                or (hourly_partial and quality != "partial")
            )
        )
        is_partial = bool(
            tracked
            and (not is_today)
            and (not at_least)
            and (not is_pre_upgrade)
            and (hourly_partial or quality == "partial")
        )
        has_hourly = bool(tracked and (not is_pre_upgrade) and (session_total_sec > 0 or not hourly_partial))
        video_recorded = bool(tracked and (not is_pre_upgrade))

        if not tracked:
            status_label = "No data"
        elif is_today:
            status_label = "In progress"
        elif at_least:
            status_label = "At least"
        elif is_partial:
            status_label = "Partial"
        else:
            status_label = ""

        return {
            "tracked": tracked,
            "is_today": is_today,
            "at_least": at_least,
            "partial": is_partial,
            "is_pre_upgrade": is_pre_upgrade,
            "has_hourly": has_hourly,
            "hourly_partial": hourly_partial,
            "video_recorded": video_recorded,
            "status_label": status_label,
            "active_seconds": int(round(active_sec)) if tracked else 0,
            "uptime_seconds": int(round(uptime_sec)) if tracked else 0,
        }

    def _get_recorded_dates_locked(self, today_str: str, include_pending: bool = True) -> list[str]:
        dates = {
            row[0]
            for row in self._conn.execute(
                """
                SELECT date FROM daily_usage WHERE active_seconds > 0 OR uptime_seconds > 0
                UNION
                SELECT DISTINCT date FROM usage_sessions
                """
            ).fetchall()
            if row[0] and row[0] <= today_str
        }
        if include_pending:
            for chunk in self._pending_sessions:
                d_s = str(chunk.get("date") or "")
                if d_s and d_s <= today_str and int(chunk.get("duration_sec") or 0) > 0:
                    dates.add(d_s)
            for d_s, u_sec in self._pending_uptime_by_day.items():
                if d_s and d_s <= today_str and u_sec > 0:
                    dates.add(d_s)
        return sorted(dates)

    def get_recorded_dates(self, today_override: Optional[date] = None) -> list[str]:
        """Return sorted list of all recorded calendar dates (ISO YYYY-MM-DD)."""
        today_str = (today_override or date.today()).isoformat()
        with self._lock:
            self._flush_locked()
            return self._get_recorded_dates_locked(today_str, include_pending=False)

    def _read_day_apps_locked(
        self, d_str: str, video_recorded: bool, include_pending: bool = False
    ) -> list[dict[str, Any]]:
        """Read normalized per-app durations for one day without altering stored app_usage sums."""
        app_map: dict[str, dict[str, Any]] = {}
        for exe_name, display_name, secs in self._conn.execute(
            "SELECT exe_name, display_name, seconds FROM app_usage WHERE date = ?",
            (d_str,),
        ).fetchall():
            norm_exe, resolved = _normalize_exe_and_display(exe_name, display_name, KNOWN_APP_NAMES)
            if norm_exe in app_map:
                app_map[norm_exe]["seconds"] += float(secs)
            else:
                app_map[norm_exe] = {"exe": norm_exe, "name": resolved, "seconds": float(secs)}

        video_by_exe: dict[str, int] = {}
        if video_recorded:
            for exe_name, dur in self._conn.execute(
                """
                SELECT exe_name, COALESCE(SUM(duration_sec), 0)
                FROM usage_sessions
                WHERE date = ? AND session_type = 'video'
                GROUP BY exe_name
                """,
                (d_str,),
            ).fetchall():
                norm_exe, _ = _normalize_exe_and_display(exe_name, "", KNOWN_APP_NAMES)
                video_by_exe[norm_exe] = video_by_exe.get(norm_exe, 0) + int(dur)

        if include_pending:
            for chunk in self._pending_sessions:
                if chunk.get("date") != d_str:
                    continue
                dur = int(chunk.get("duration_sec") or 0)
                if dur <= 0:
                    continue
                norm_exe, resolved = _normalize_exe_and_display(
                    str(chunk.get("exe_name") or ""),
                    str(chunk.get("display_name") or ""),
                    KNOWN_APP_NAMES,
                )
                if norm_exe in app_map:
                    app_map[norm_exe]["seconds"] += float(dur)
                else:
                    app_map[norm_exe] = {"exe": norm_exe, "name": resolved, "seconds": float(dur)}
                if video_recorded and chunk.get("session_type") == "video":
                    video_by_exe[norm_exe] = video_by_exe.get(norm_exe, 0) + dur

        raw_list = [
            {
                "exe": item["exe"],
                "name": item["name"],
                "seconds": int(round(item["seconds"])),
                "minutes": round(item["seconds"] / 60.0, 1),
                "video_seconds": video_by_exe.get(item["exe"], 0) if video_recorded else None,
                "is_unattributed": item["exe"] == UNATTRIBUTED_EXE,
                "note": UNATTRIBUTED_NOTE if item["exe"] == UNATTRIBUTED_EXE else "",
            }
            for item in app_map.values()
            if item["seconds"] >= 1.0
        ]
        raw_list.sort(key=lambda r: r["seconds"], reverse=True)
        total_app_sec = sum(r["seconds"] for r in raw_list)
        for item in raw_list:
            item["share_pct"] = round((item["seconds"] / total_app_sec) * 100.0, 1) if total_app_sec > 0 else 0.0
        return raw_list

    def get_day_view(
        self, day: date | str, today_override: Optional[date] = None
    ) -> dict[str, Any]:
        """Return full Day view breakdown: total, video portion, 24h bins, and all apps."""
        d_obj = day if isinstance(day, date) else date.fromisoformat(day)
        d_str = d_obj.isoformat()
        today = today_override or date.today()
        today_str = today.isoformat()

        with self._lock:
            self._flush_locked()
            upgrade_day, upgrade_ts = self._get_upgrade_meta_locked()
            daily_row = self._conn.execute(
                """
                SELECT active_seconds, uptime_seconds, COALESCE(quality, ''), COALESCE(hourly_partial, 0)
                FROM daily_usage WHERE date = ?
                """,
                (d_str,),
            ).fetchone()
            daily_tuple = (
                (float(daily_row[0]), float(daily_row[1]), str(daily_row[2] or ""), bool(daily_row[3]))
                if daily_row is not None
                else None
            )

            sess_type_rows = dict(
                self._conn.execute(
                    """
                    SELECT session_type, COALESCE(SUM(duration_sec), 0)
                    FROM usage_sessions WHERE date = ? GROUP BY session_type
                    """,
                    (d_str,),
                ).fetchall()
            )
            sess_active_sec = int(sess_type_rows.get("active", 0))
            sess_video_sec = int(sess_type_rows.get("video", 0))
            sess_total_sec = sess_active_sec + sess_video_sec

            cls = self._classify_day_state(
                d_str=d_str,
                today_str=today_str,
                upgrade_day=upgrade_day,
                daily_row=daily_tuple,
                session_total_sec=sess_total_sec,
            )

            hourly_rows: dict[int, tuple[int, int]] = {}
            if cls["has_hourly"]:
                for hr, s_type, dur in self._conn.execute(
                    """
                    SELECT hour, session_type, COALESCE(SUM(duration_sec), 0)
                    FROM usage_sessions WHERE date = ?
                    GROUP BY hour, session_type
                    """,
                    (d_str,),
                ).fetchall():
                    h_i = int(hr)
                    prev_a, prev_v = hourly_rows.get(h_i, (0, 0))
                    if s_type == "video":
                        hourly_rows[h_i] = (prev_a, prev_v + int(dur))
                    else:
                        hourly_rows[h_i] = (prev_a + int(dur), prev_v)

            apps = self._read_day_apps_locked(d_str, cls["video_recorded"]) if cls["tracked"] else []

        hours = [
            {
                "hour": h,
                "label": f"{h:02d}:00",
                "short_label": f"{h:02d}",
                "active_seconds": hourly_rows.get(h, (0, 0))[0],
                "video_seconds": hourly_rows.get(h, (0, 0))[1],
                "total_seconds": hourly_rows.get(h, (0, 0))[0] + hourly_rows.get(h, (0, 0))[1],
            }
            for h in range(24)
        ]

        upgrade_time_label = (
            datetime.fromtimestamp(upgrade_ts).strftime("%H:%M") if upgrade_ts else None
        )
        hourly_note = ""
        if cls["tracked"] and not cls["has_hourly"]:
            hourly_note = "Hourly detail not recorded"
        elif cls["tracked"] and cls["partial"] and cls["hourly_partial"]:
            hourly_note = (
                f"Partial: hourly detail recorded after upgrade ({upgrade_time_label}) only"
                if upgrade_time_label and d_str == upgrade_day
                else "Partial: only part of this day was recorded"
            )

        video_note = ""
        if cls["tracked"]:
            if not cls["video_recorded"]:
                video_note = "Not recorded"
            elif cls["partial"] and cls["hourly_partial"]:
                video_note = (
                    f"{sess_video_sec}s after upgrade (earlier not recorded)"
                    if sess_video_sec < 60
                    else f"{round(sess_video_sec / 60.0, 1)}m after upgrade (earlier not recorded)"
                )

        app_sum_sec = sum(a["seconds"] for a in apps)
        return {
            "date": d_str,
            "full_label": d_obj.strftime("%a, %b %d, %Y") + (" (Today)" if cls["is_today"] else ""),
            "short_label": "Today" if cls["is_today"] else d_obj.strftime("%a, %b %d"),
            **cls,
            "total_seconds": cls["active_seconds"],
            "app_sum_seconds": app_sum_sec,
            "post_upgrade_seconds": sess_total_sec,
            "video_seconds": sess_video_sec if cls["video_recorded"] else None,
            "active_only_seconds": sess_active_sec if cls["video_recorded"] else None,
            "hourly_note": hourly_note,
            "video_note": video_note,
            "hours": hours if cls["has_hourly"] else [],
            "apps": apps,
        }

    def _build_week_window_locked(
        self, week_start: date, today: date, upgrade_day: Optional[str]
    ) -> dict[str, Any]:
        today_str = today.isoformat()
        week_end = week_start + timedelta(days=6)
        w_start_s = week_start.isoformat()
        w_end_s = week_end.isoformat()

        daily_map = {
            row[0]: (float(row[1]), float(row[2]), str(row[3] or ""), bool(row[4]))
            for row in self._conn.execute(
                """
                SELECT date, active_seconds, uptime_seconds,
                       COALESCE(quality, ''), COALESCE(hourly_partial, 0)
                FROM daily_usage WHERE date >= ? AND date <= ?
                """,
                (w_start_s, w_end_s),
            ).fetchall()
        }
        session_map: dict[str, tuple[int, int]] = {}
        for d_s, s_type, dur in self._conn.execute(
            """
            SELECT date, session_type, COALESCE(SUM(duration_sec), 0)
            FROM usage_sessions WHERE date >= ? AND date <= ?
            GROUP BY date, session_type
            """,
            (w_start_s, w_end_s),
        ).fetchall():
            pa, pv = session_map.get(d_s, (0, 0))
            if s_type == "video":
                session_map[d_s] = (pa, pv + int(dur))
            else:
                session_map[d_s] = (pa + int(dur), pv)

        days: list[dict[str, Any]] = []
        for offset in range(7):
            d = week_start + timedelta(days=offset)
            d_s = d.isoformat()
            is_future = d > today
            sa, sv = session_map.get(d_s, (0, 0))
            cls = self._classify_day_state(
                d_str=d_s,
                today_str=today_str,
                upgrade_day=upgrade_day,
                daily_row=daily_map.get(d_s),
                session_total_sec=sa + sv,
            )
            days.append(
                {
                    "date": d_s,
                    "day": "Today" if cls["is_today"] else d.strftime("%a"),
                    "full_label": d.strftime("%a, %b %d") + (" (Today)" if cls["is_today"] else ""),
                    "is_future": is_future,
                    **cls,
                    "active_minutes": round(cls["active_seconds"] / 60.0, 1),
                    "uptime_minutes": round(cls["uptime_seconds"] / 60.0, 1),
                    "video_seconds": sv if cls["video_recorded"] else None,
                    "active_only_seconds": sa if cls["video_recorded"] else None,
                }
            )

        tracked_days = [d for d in days if d["tracked"]]
        completed_days = [d for d in tracked_days if not d["is_today"]]
        total_sec = sum(d["active_seconds"] for d in tracked_days)
        completed_avg_sec = (
            sum(d["active_seconds"] for d in completed_days) / len(completed_days)
            if completed_days
            else None
        )
        tracked_avg_sec = total_sec / len(tracked_days) if tracked_days else None

        app_agg: dict[str, dict[str, Any]] = {}
        for exe_name, display_name, secs in self._conn.execute(
            "SELECT exe_name, display_name, seconds FROM app_usage WHERE date >= ? AND date <= ?",
            (w_start_s, min(w_end_s, today_str)),
        ).fetchall():
            norm_exe, resolved = _normalize_exe_and_display(exe_name, display_name, KNOWN_APP_NAMES)
            if norm_exe in app_agg:
                app_agg[norm_exe]["seconds"] += float(secs)
            else:
                app_agg[norm_exe] = {"exe": norm_exe, "name": resolved, "seconds": float(secs)}

        apps_sorted = sorted(app_agg.values(), key=lambda x: x["seconds"], reverse=True)
        app_sum = sum(int(round(a["seconds"])) for a in apps_sorted if a["seconds"] >= 1.0)
        top_apps = [
            {
                "exe": a["exe"],
                "name": a["name"],
                "seconds": int(round(a["seconds"])),
                "minutes": round(a["seconds"] / 60.0, 1),
                "share_pct": round((int(round(a["seconds"])) / app_sum) * 100.0, 1) if app_sum > 0 else 0.0,
                "is_unattributed": a["exe"] == UNATTRIBUTED_EXE,
                "note": UNATTRIBUTED_NOTE if a["exe"] == UNATTRIBUTED_EXE else "",
            }
            for a in apps_sorted
            if a["seconds"] >= 1.0
        ]

        label = f"{week_start.strftime('%b %d')} – {week_end.strftime('%b %d, %Y')}"
        return {
            "start_date": w_start_s,
            "end_date": w_end_s,
            "label": label,
            "days": days,
            "tracked_days_count": len(tracked_days),
            "completed_days_count": len(completed_days),
            "total_seconds": total_sec,
            "completed_avg_seconds": int(round(completed_avg_sec)) if completed_avg_sec is not None else None,
            "tracked_avg_seconds": int(round(tracked_avg_sec)) if tracked_avg_sec is not None else None,
            "has_at_least": any(d["at_least"] for d in tracked_days),
            "completed_has_at_least": any(d["at_least"] for d in completed_days),
            "has_partial": any(d["partial"] for d in tracked_days),
            "top_apps": top_apps,
        }

    def get_week_view(
        self, week_offset: int = 0, today_override: Optional[date] = None
    ) -> dict[str, Any]:
        """Return calendar-week (Mon-Sun) Digital Wellbeing data with guarded previous-week comparison."""
        offset_clamped = min(0, int(week_offset))
        today = today_override or date.today()
        cur_monday = today - timedelta(days=today.weekday()) + timedelta(weeks=offset_clamped)
        prev_monday = cur_monday - timedelta(weeks=1)

        with self._lock:
            self._flush_locked()
            upgrade_day, _ = self._get_upgrade_meta_locked()
            cur = self._build_week_window_locked(cur_monday, today, upgrade_day)
            prev = self._build_week_window_locked(prev_monday, today, upgrade_day)
            min_date_row = self._conn.execute("SELECT MIN(date) FROM daily_usage").fetchone()
            min_date = min_date_row[0] if min_date_row and min_date_row[0] else None

        can_go_prev = bool(min_date and min_date < cur["start_date"])
        can_go_next = offset_clamped < 0

        cur_n = cur["tracked_days_count"]
        prev_n = prev["tracked_days_count"]
        if cur_n > 0 and prev_n > 0:
            if cur["has_at_least"] or prev["has_at_least"]:
                if cur["has_at_least"] and prev["has_at_least"]:
                    why = "Both weeks contain 'At least' days"
                elif prev["has_at_least"]:
                    why = "Previous week contains 'At least' days"
                else:
                    why = "Current week contains 'At least' days"
                day_counts = (
                    f"This week: {cur_n} tracked day{'s' if cur_n != 1 else ''} · "
                    f"Prev week: {prev_n} tracked day{'s' if prev_n != 1 else ''}"
                )
                comparison = {
                    "available": False,
                    "not_comparable": True,
                    "label": "Not comparable",
                    "cur_tracked_days": cur_n,
                    "prev_tracked_days": prev_n,
                    "reason": f"{why} ({day_counts})",
                }
            else:
                # Prefer completed-day daily averages when both weeks have completed days; otherwise tracked avg
                use_completed = cur["completed_days_count"] > 0 and prev["completed_days_count"] > 0
                if use_completed:
                    cur_base = float(cur["completed_avg_seconds"] or 0)
                    prev_base = float(prev["completed_avg_seconds"] or 0)
                    basis = "completed daily avg"
                    cur_basis_days = cur["completed_days_count"]
                    prev_basis_days = prev["completed_days_count"]
                else:
                    cur_base = float(cur["tracked_avg_seconds"] or 0)
                    prev_base = float(prev["tracked_avg_seconds"] or 0)
                    basis = "tracked daily avg"
                    cur_basis_days = cur_n
                    prev_basis_days = prev_n

                delta_sec = int(round(cur_base - prev_base))
                delta_pct = round(((cur_base - prev_base) / prev_base) * 100.0, 1) if prev_base > 0 else None
                comparison = {
                    "available": True,
                    "not_comparable": False,
                    "basis": basis,
                    "cur_tracked_days": cur_n,
                    "prev_tracked_days": prev_n,
                    "cur_basis_days": cur_basis_days,
                    "prev_basis_days": prev_basis_days,
                    "cur_avg_seconds": int(round(cur_base)),
                    "prev_avg_seconds": int(round(prev_base)),
                    "delta_avg_seconds": delta_sec,
                    "delta_pct": delta_pct,
                    "prev_total_seconds": prev["total_seconds"],
                    "note": f"This week: {cur_n} tracked day{'s' if cur_n != 1 else ''} · Prev week: {prev_n} tracked day{'s' if prev_n != 1 else ''}",
                }
        else:
            reason = (
                "Previous week has no tracked data"
                if cur_n > 0
                else "Selected week has no tracked data"
            )
            comparison = {
                "available": False,
                "not_comparable": False,
                "cur_tracked_days": cur_n,
                "prev_tracked_days": prev_n,
                "reason": reason,
            }

        return {
            "week_offset": offset_clamped,
            "can_go_prev": can_go_prev,
            "can_go_next": can_go_next,
            **cur,
            "comparison": comparison,
        }

    def get_app_history(
        self, exe_name: str, today_override: Optional[date] = None
    ) -> dict[str, Any]:
        """Return per-day recorded history for a single application executable."""
        target, resolved_display = _normalize_exe_and_display(exe_name, exe_name, KNOWN_APP_NAMES)
        today = today_override or date.today()
        today_str = today.isoformat()

        with self._lock:
            self._flush_locked()
            upgrade_day, _ = self._get_upgrade_meta_locked()
            if target == "WinStance.exe":
                raw_rows = self._conn.execute(
                    """
                    SELECT date, display_name, seconds
                    FROM app_usage WHERE LOWER(exe_name) IN ('winstance.exe', 'laptopmanager.exe', 'main.py')
                    ORDER BY date DESC
                    """
                ).fetchall()
            else:
                raw_rows = self._conn.execute(
                    """
                    SELECT date, display_name, seconds
                    FROM app_usage WHERE LOWER(exe_name) = ?
                    ORDER BY date DESC
                    """,
                    (target.lower(),),
                ).fetchall()

            by_date_app: dict[str, tuple[str, float]] = {}
            for d_s, disp, secs in raw_rows:
                prev_disp, prev_secs = by_date_app.get(d_s, (disp, 0.0))
                by_date_app[d_s] = (disp or prev_disp, prev_secs + float(secs))

            daily_rows = {
                row[0]: (float(row[1]), float(row[2]), str(row[3] or ""), bool(row[4]))
                for row in self._conn.execute(
                    "SELECT date, active_seconds, uptime_seconds, COALESCE(quality, ''), COALESCE(hourly_partial, 0) FROM daily_usage"
                ).fetchall()
            }
            sess_totals: dict[str, tuple[int, int]] = {}
            for d_s, s_type, dur in self._conn.execute(
                """
                SELECT date, session_type, COALESCE(SUM(duration_sec), 0)
                FROM usage_sessions WHERE LOWER(exe_name) = ?
                GROUP BY date, session_type
                """,
                (target.lower(),),
            ).fetchall():
                pa, pv = sess_totals.get(d_s, (0, 0))
                if s_type == "video":
                    sess_totals[d_s] = (pa, pv + int(dur))
                else:
                    sess_totals[d_s] = (pa + int(dur), pv)

            day_sess_all = dict(
                self._conn.execute(
                    "SELECT date, COALESCE(SUM(duration_sec), 0) FROM usage_sessions GROUP BY date"
                ).fetchall()
            )

        history: list[dict[str, Any]] = []
        for d_s in sorted(by_date_app.keys(), reverse=True):
            disp, secs = by_date_app[d_s]
            if target not in ("WinStance.exe", UNATTRIBUTED_EXE, "Unknown") and disp:
                resolved_display = KNOWN_APP_NAMES.get(target.lower(), disp)
            cls = self._classify_day_state(
                d_str=d_s,
                today_str=today_str,
                upgrade_day=upgrade_day,
                daily_row=daily_rows.get(d_s),
                session_total_sec=int(day_sess_all.get(d_s, 0)),
            )
            _, app_vid_sec = sess_totals.get(d_s, (0, 0))
            d_obj = date.fromisoformat(d_s)
            history.append(
                {
                    "date": d_s,
                    "day_short": "Today" if cls["is_today"] else d_obj.strftime("%a"),
                    "full_label": d_obj.strftime("%a, %b %d, %Y") + (" (Today)" if cls["is_today"] else ""),
                    "seconds": int(round(secs)),
                    "minutes": round(secs / 60.0, 1),
                    "video_seconds": app_vid_sec if cls["video_recorded"] else None,
                    "status_label": cls["status_label"],
                    "at_least": cls["at_least"],
                    "partial": cls["partial"],
                    "is_today": cls["is_today"],
                }
            )

        total_sec = sum(item["seconds"] for item in history)
        return {
            "exe": target,
            "name": resolved_display,
            "total_seconds": total_sec,
            "days_used": len(history),
            "has_at_least": any(h["at_least"] for h in history),
            "history": history,
        }

    def get_usage_snapshot(
        self, top_n: int = 6, today_override: Optional[date] = None
    ) -> dict[str, Any]:
        """Return 7-day history ending today, live today active screen time, and top foreground apps."""
        today = today_override or date.today()
        today_str = today.isoformat()
        start_day = today - timedelta(days=6)

        with self._lock:
            upgrade_day, _ = self._get_upgrade_meta_locked()
            daily_rows = {
                row[0]: (float(row[1]), float(row[2]), str(row[3] or ""), bool(row[4]))
                for row in self._conn.execute(
                    """
                    SELECT date, active_seconds, uptime_seconds,
                           COALESCE(quality, ''), COALESCE(hourly_partial, 0)
                    FROM daily_usage WHERE date >= ? AND date <= ?
                    """,
                    (start_day.isoformat(), today_str),
                ).fetchall()
            }
            session_map = dict(
                self._conn.execute(
                    """
                    SELECT date, COALESCE(SUM(duration_sec), 0)
                    FROM usage_sessions WHERE date >= ? AND date <= ?
                    GROUP BY date
                    """,
                    (start_day.isoformat(), today_str),
                ).fetchall()
            )

            # Include unsaved in-memory buffered seconds so live UI updates without DB writes
            start_str = start_day.isoformat()
            pending_active: dict[str, int] = {}
            for chunk in self._pending_sessions:
                d_s = str(chunk.get("date") or "")
                dur = int(chunk.get("duration_sec") or 0)
                if start_str <= d_s <= today_str and dur > 0:
                    pending_active[d_s] = pending_active.get(d_s, 0) + dur
                    session_map[d_s] = int(session_map.get(d_s, 0)) + dur

            for d_s in set(pending_active.keys()) | {
                d_k for d_k in self._pending_uptime_by_day if start_str <= d_k <= today_str
            }:
                a_add = float(pending_active.get(d_s, 0))
                u_add = float(self._pending_uptime_by_day.get(d_s, 0.0))
                if a_add <= 0 and u_add <= 0:
                    continue
                if d_s in daily_rows:
                    prev_a, prev_u, q, hp = daily_rows[d_s]
                    daily_rows[d_s] = (prev_a + a_add, prev_u + u_add, q, hp)
                else:
                    daily_rows[d_s] = (a_add, u_add, "", False)

            app_list_today = self._read_day_apps_locked(
                today_str, video_recorded=True, include_pending=True
            )
            recorded_dates = self._get_recorded_dates_locked(today_str, include_pending=True)

        weekly_history: list[dict[str, Any]] = []
        for offset in range(7):
            d = start_day + timedelta(days=offset)
            d_str = d.isoformat()
            cls = self._classify_day_state(
                d_str=d_str,
                today_str=today_str,
                upgrade_day=upgrade_day,
                daily_row=daily_rows.get(d_str),
                session_total_sec=int(session_map.get(d_str, 0)),
            )
            weekly_history.append(
                {
                    "date": d_str,
                    "day": "Today" if cls["is_today"] else d.strftime("%a"),
                    "full_label": f"{d.strftime('%a, %b %d')}" + (" (Today)" if cls["is_today"] else ""),
                    **cls,
                    "active_minutes": round(cls["active_seconds"] / 60.0, 1),
                    "uptime_minutes": round(cls["uptime_seconds"] / 60.0, 1),
                    "active_hours": round(cls["active_seconds"] / 3600.0, 1),
                    "uptime_hours": round(cls["uptime_seconds"] / 3600.0, 1),
                }
            )

        top_apps = app_list_today[:top_n]
        today_active_sec = daily_rows.get(today_str, (0.0, 0.0, "", False))[0]
        live_uptime_min = max(0, int((time.time() - psutil.boot_time()) // 60))

        return {
            "idle_threshold_min": int(round(self._idle_threshold_sec // 60)),
            "live_uptime_min": live_uptime_min,
            "screen_time_today_sec": int(round(today_active_sec)),
            "screen_time_today_min": round(today_active_sec / 60.0, 1),
            "weekly_history": weekly_history,
            "top_apps": top_apps,
            "recorded_dates": recorded_dates,
            "today_date": today_str,
        }

    def set_idle_threshold_minutes(self, minutes: int) -> int:
        """Update idle threshold (in minutes) safely at runtime and return applied minutes."""
        clamped = max(1, min(60, int(minutes)))
        with self._lock:
            self._idle_threshold_sec = float(clamped * 60)
        return clamped

    @staticmethod
    def _csv_safe_cell(value: object) -> str:
        """Prefix spreadsheet formula triggers (=, +, -, @ or leading tab/CR/LF) with an apostrophe."""
        text = str(value or "")
        stripped = text.lstrip(" \t\r\n")
        if text[:1] in ("\t", "\r", "\n") or stripped[:1] in ("=", "+", "-", "@"):
            return f"'{text}"
        return text

    def export_usage_csv(self, out_path: Path, today_override: Optional[date] = None) -> dict[str, Any]:
        """Export recorded daily & per-app screen-time history (no titles or URLs) to CSV."""
        today = today_override or date.today()
        recorded = self.get_recorded_dates(today_override=today)
        rows_written = 0
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "date",
                    "status",
                    "day_active_seconds",
                    "day_video_seconds",
                    "app_exe",
                    "app_name",
                    "app_seconds",
                    "app_video_seconds",
                ]
            )
            for d_str in recorded:
                dv = self.get_day_view(d_str, today_override=today)
                day_status = self._csv_safe_cell(dv.get("status_label") or "Complete")
                day_tot = int(dv.get("total_seconds") or 0)
                day_vid = dv.get("video_seconds")
                day_vid_str = "" if day_vid is None else str(int(day_vid))
                apps = dv.get("apps") or []
                if not apps:
                    writer.writerow([d_str, day_status, day_tot, day_vid_str, "", "", 0, ""])
                    rows_written += 1
                    continue
                for a in apps:
                    av = a.get("video_seconds")
                    writer.writerow(
                        [
                            d_str,
                            day_status,
                            day_tot,
                            day_vid_str,
                            self._csv_safe_cell(a.get("exe") or ""),
                            self._csv_safe_cell(a.get("name") or ""),
                            int(a.get("seconds") or 0),
                            "" if av is None else str(int(av)),
                        ]
                    )
                    rows_written += 1
        return {"ok": True, "path": str(out), "rows": rows_written, "days": len(recorded)}


def migrate_hidden_desktop_unattributed(
    conn: sqlite3.Connection,
    hidden_spans: tuple[tuple[int, int], ...] = HIDDEN_DESKTOP_UNKNOWN_SPANS,
) -> dict[str, Any]:
    """One-time idempotent migration renaming only hidden-desktop Unknown sessions to 'Unattributed'.

    Leaves real-desktop Unknown rows untouched and preserves all daily, app, and session totals.
    """
    existing = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'hidden_desktop_unattributed_v1'"
    ).fetchone()
    if existing and str(existing[0]) == "1":
        return {"migrated": False, "moved_by_date": {}}

    clauses = " OR ".join("(start_ts >= ? AND end_ts <= ?)" for _ in hidden_spans)
    params: list[int] = []
    for s_ts, e_ts in hidden_spans:
        params.extend((int(s_ts), int(e_ts)))

    rows = conn.execute(
        f"""
        SELECT id, date, duration_sec
        FROM usage_sessions
        WHERE exe_name = 'Unknown' AND ({clauses})
        """,
        params,
    ).fetchall()

    moved_by_date: dict[str, int] = {}
    session_ids: list[int] = []
    for sid, d_str, dur in rows:
        session_ids.append(int(sid))
        moved_by_date[d_str] = moved_by_date.get(d_str, 0) + int(dur)

    with conn:
        if session_ids:
            q_marks = ",".join("?" for _ in session_ids)
            conn.execute(
                f"UPDATE usage_sessions SET exe_name = ?, display_name = ? WHERE id IN ({q_marks})",
                [UNATTRIBUTED_EXE, UNATTRIBUTED_DISPLAY, *session_ids],
            )
            for d_str, moved_sec in moved_by_date.items():
                cur_row = conn.execute(
                    "SELECT seconds FROM app_usage WHERE date = ? AND exe_name = 'Unknown'",
                    (d_str,),
                ).fetchone()
                if cur_row is not None:
                    rem = float(cur_row[0]) - float(moved_sec)
                    if rem < 0.5:
                        conn.execute(
                            "DELETE FROM app_usage WHERE date = ? AND exe_name = 'Unknown'",
                            (d_str,),
                        )
                    else:
                        conn.execute(
                            "UPDATE app_usage SET seconds = ? WHERE date = ? AND exe_name = 'Unknown'",
                            (rem, d_str),
                        )
                conn.execute(
                    """
                    INSERT INTO app_usage (date, exe_name, display_name, seconds)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(date, exe_name) DO UPDATE SET
                        display_name = excluded.display_name,
                        seconds = seconds + excluded.seconds
                    """,
                    (d_str, UNATTRIBUTED_EXE, UNATTRIBUTED_DISPLAY, float(moved_sec)),
                )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('hidden_desktop_unattributed_v1', '1')"
        )

    return {"migrated": bool(session_ids), "moved_by_date": moved_by_date, "session_count": len(session_ids)}
