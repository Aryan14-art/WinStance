"""SQLite-backed screen time and foreground app usage tracker (Stage 3)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any, Optional

import psutil

from backend.config import get_data_dir

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
version_dll = ctypes.windll.version

DESKTOP_READOBJECTS = 0x0001
IDLE_THRESHOLD_SECONDS = 300.0  # 5 minutes

KNOWN_APP_NAMES: dict[str, str] = {
    "searchhost.exe": "Windows Search",
}


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def get_idle_seconds() -> float:
    """Return seconds elapsed since the last keyboard or mouse input."""
    lii = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    elapsed_ms = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def is_workstation_locked() -> bool:
    """Return True when the active desktop cannot be opened (lock screen / UAC)."""
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not hdesk:
        return True
    user32.CloseDesktop(hdesk)
    return False


def detect_sleep_gap(dt_mono: float, dt_wall: float) -> bool:
    """Return True when monotonic or wall-clock delta indicates system sleep/hibernation."""
    return dt_mono > 5.0 or abs(dt_wall - dt_mono) > 5.0


def _read_exe_display_name(exe_path: str, exe_name: str) -> str:
    """Read known override or PE FileDescription/ProductName (never window titles)."""
    known = KNOWN_APP_NAMES.get(exe_name.lower())
    if known:
        return known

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


def _resolve_uwp_child_pid(parent_hwnd: int, parent_pid: int) -> int:
    """For ApplicationFrameHost.exe windows, locate the hosted UWP child process PID."""
    found_pid = parent_pid
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(child_hwnd: int, _lparam: int) -> bool:
        nonlocal found_pid
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(pid))
        if pid.value and pid.value != parent_pid:
            found_pid = pid.value
            return False
        return True

    user32.EnumChildWindows(parent_hwnd, enum_proc(callback), 0)
    return found_pid


class UsageTracker:
    """Tracks active screen time (excluding >=5m idle, lock, sleep), foreground apps, and daily/weekly history."""

    def __init__(self, db_path: Optional[Path] = None, seed_boot_uptime: bool = True) -> None:
        self.db_path = db_path or (get_data_dir() / "usage.db")
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

        self._display_name_cache: dict[str, str] = {}
        self._pending_day: str = date.today().isoformat()
        self._pending_active_sec: float = 0.0
        self._pending_uptime_sec: float = 0.0
        self._pending_apps: dict[tuple[str, str], float] = {}
        self._last_flush_mono = time.monotonic()

        if seed_boot_uptime:
            self._seed_today_boot_uptime()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_usage (
                    date TEXT PRIMARY KEY,
                    active_seconds REAL NOT NULL DEFAULT 0,
                    uptime_seconds REAL NOT NULL DEFAULT 0,
                    quality TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(daily_usage)").fetchall()
            }
            if "quality" not in cols:
                self._conn.execute(
                    "ALTER TABLE daily_usage ADD COLUMN quality TEXT NOT NULL DEFAULT ''"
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

    def _seed_today_boot_uptime(self) -> None:
        """Ensure today's uptime in DB reflects Windows boot duration for today."""
        now_dt = datetime.now()
        today_str = now_dt.date().isoformat()
        midnight_ts = datetime.combine(now_dt.date(), datetime.min.time()).timestamp()
        since_boot = max(0.0, time.time() - psutil.boot_time())
        since_midnight = max(0.0, time.time() - midnight_ts)
        boot_uptime_today = min(since_boot, since_midnight)

        with self._lock:
            row = self._conn.execute(
                "SELECT uptime_seconds FROM daily_usage WHERE date = ?", (today_str,)
            ).fetchone()
            existing = float(row[0]) if row else 0.0
            if boot_uptime_today > existing or row is None:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO daily_usage (date, active_seconds, uptime_seconds)
                        VALUES (?, 0, ?)
                        ON CONFLICT(date) DO UPDATE SET uptime_seconds = MAX(uptime_seconds, excluded.uptime_seconds)
                        """,
                        (today_str, boot_uptime_today),
                    )

    def resolve_app_identity(
        self,
        pid: int,
        exe_name: str,
        exe_path: str,
        own_pid: Optional[int] = None,
    ) -> tuple[str, str]:
        """Resolve (storage_exe_name, display_name), distinguishing only this app's own PID."""
        current_pid = os.getpid() if own_pid is None else own_pid
        if pid == current_pid:
            return "LaptopManager.exe", "Laptop Manager"

        known = KNOWN_APP_NAMES.get(exe_name.lower())
        if known:
            return exe_name, known

        cache_key = exe_path or exe_name
        display_name = self._display_name_cache.get(cache_key)
        if display_name is None:
            display_name = _read_exe_display_name(exe_path, exe_name)
            self._display_name_cache[cache_key] = display_name
        return exe_name, display_name

    def _get_foreground_app(self) -> Optional[tuple[str, str]]:
        """Return (exe_name, display_name) for the foreground window's process, never reading titles."""
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None

        target_pid = pid.value
        try:
            proc = psutil.Process(target_pid)
            exe_name = proc.name()
            if exe_name.lower() == "applicationframehost.exe":
                child_pid = _resolve_uwp_child_pid(hwnd, target_pid)
                if child_pid != target_pid:
                    proc = psutil.Process(child_pid)
                    exe_name = proc.name()
                    target_pid = child_pid
            exe_path = proc.exe()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return None

        if not exe_name:
            return None

        return self.resolve_app_identity(target_pid, exe_name, exe_path)

    def _flush_locked(self) -> None:
        """Persist buffered increments into SQLite (caller must hold self._lock)."""
        if (
            self._pending_active_sec <= 0
            and self._pending_uptime_sec <= 0
            and not self._pending_apps
        ):
            self._last_flush_mono = time.monotonic()
            return

        day = self._pending_day
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO daily_usage (date, active_seconds, uptime_seconds)
                VALUES (?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    active_seconds = active_seconds + excluded.active_seconds,
                    uptime_seconds = uptime_seconds + excluded.uptime_seconds
                """,
                (day, self._pending_active_sec, self._pending_uptime_sec),
            )
            for (exe_name, display_name), secs in self._pending_apps.items():
                if secs <= 0:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO app_usage (date, exe_name, display_name, seconds)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(date, exe_name) DO UPDATE SET
                        display_name = excluded.display_name,
                        seconds = seconds + excluded.seconds
                    """,
                    (day, exe_name, display_name, secs),
                )

        self._pending_active_sec = 0.0
        self._pending_uptime_sec = 0.0
        self._pending_apps.clear()
        self._last_flush_mono = time.monotonic()

    def record_tick(
        self,
        dt_seconds: float,
        idle_seconds: float,
        locked: bool,
        slept: bool,
        foreground_app: Optional[tuple[str, str]],
        today_str: Optional[str] = None,
    ) -> None:
        """Apply one sampling tick to daily screen time, uptime, and foreground app usage."""
        if slept or dt_seconds <= 0:
            return

        day = today_str or date.today().isoformat()
        with self._lock:
            if day != self._pending_day:
                self._flush_locked()
                self._pending_day = day

            self._pending_uptime_sec += dt_seconds
            if not locked and idle_seconds < IDLE_THRESHOLD_SECONDS:
                self._pending_active_sec += dt_seconds
                if foreground_app is not None:
                    self._pending_apps[foreground_app] = (
                        self._pending_apps.get(foreground_app, 0.0) + dt_seconds
                    )

            if (time.monotonic() - self._last_flush_mono) >= 10.0:
                self._flush_locked()

    def _run_loop(self) -> None:
        prev_mono = time.monotonic()
        prev_wall = time.time()

        while not self._stop_event.wait(1.0):
            now_mono = time.monotonic()
            now_wall = time.time()
            dt_mono = now_mono - prev_mono
            dt_wall = now_wall - prev_wall
            prev_mono = now_mono
            prev_wall = now_wall

            if detect_sleep_gap(dt_mono, dt_wall):
                continue

            locked = is_workstation_locked()
            idle_sec = get_idle_seconds()
            fg_app = None if (locked or idle_sec >= IDLE_THRESHOLD_SECONDS) else self._get_foreground_app()

            self.record_tick(
                dt_seconds=min(2.0, max(0.0, dt_mono)),
                idle_seconds=idle_sec,
                locked=locked,
                slept=False,
                foreground_app=fg_app,
            )

    def start(self) -> None:
        """Start background 1s usage tracking thread."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="UsageTracker")
        self._thread.start()

    def stop(self) -> None:
        """Flush buffered usage metrics to SQLite and stop background thread."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        with self._lock:
            self._flush_locked()
            self._conn.close()

    def get_usage_snapshot(
        self, top_n: int = 6, today_override: Optional[date] = None
    ) -> dict[str, Any]:
        """Return 7-day history ending today, live today active screen time, and top foreground apps."""
        today = today_override or date.today()
        today_str = today.isoformat()
        start_day = today - timedelta(days=6)

        with self._lock:
            daily_rows = {
                row[0]: (float(row[1]), float(row[2]), str(row[3] or ""))
                for row in self._conn.execute(
                    "SELECT date, active_seconds, uptime_seconds, COALESCE(quality, '') FROM daily_usage WHERE date >= ? AND date <= ?",
                    (start_day.isoformat(), today_str),
                ).fetchall()
            }

            has_pending = (
                self._pending_active_sec > 0
                or self._pending_uptime_sec > 0
                or bool(self._pending_apps)
            )
            if has_pending and start_day.isoformat() <= self._pending_day <= today_str:
                cur_a, cur_u, cur_q = daily_rows.get(self._pending_day, (0.0, 0.0, ""))
                daily_rows[self._pending_day] = (
                    cur_a + self._pending_active_sec,
                    cur_u + self._pending_uptime_sec,
                    cur_q,
                )

            app_totals: dict[str, dict[str, Any]] = {}
            for exe_name, display_name, secs in self._conn.execute(
                "SELECT exe_name, display_name, seconds FROM app_usage WHERE date = ?",
                (today_str,),
            ).fetchall():
                norm_exe = "LaptopManager.exe" if exe_name.lower() == "main.py" else exe_name
                resolved_name = (
                    "Laptop Manager"
                    if norm_exe == "LaptopManager.exe"
                    else KNOWN_APP_NAMES.get(norm_exe.lower(), display_name)
                )
                if norm_exe in app_totals:
                    app_totals[norm_exe]["seconds"] += float(secs)
                else:
                    app_totals[norm_exe] = {
                        "exe": norm_exe,
                        "name": resolved_name,
                        "seconds": float(secs),
                    }

            if self._pending_day == today_str:
                for (exe_name, display_name), secs in self._pending_apps.items():
                    norm_exe = "LaptopManager.exe" if exe_name.lower() == "main.py" else exe_name
                    resolved_name = (
                        "Laptop Manager" if norm_exe == "LaptopManager.exe" else display_name
                    )
                    if norm_exe in app_totals:
                        app_totals[norm_exe]["seconds"] += secs
                        app_totals[norm_exe]["name"] = resolved_name
                    else:
                        app_totals[norm_exe] = {
                            "exe": norm_exe,
                            "name": resolved_name,
                            "seconds": float(secs),
                        }

        weekly_history: list[dict[str, Any]] = []
        for offset in range(7):
            d = start_day + timedelta(days=offset)
            d_str = d.isoformat()
            is_today = d == today
            tracked = d_str in daily_rows
            active_sec, uptime_sec, quality = daily_rows.get(d_str, (0.0, 0.0, ""))
            at_least = bool(tracked and not is_today and quality == "at_least")
            status_label = "In progress" if is_today else ("At least" if at_least else "")
            weekly_history.append(
                {
                    "date": d_str,
                    "day": "Today" if is_today else d.strftime("%a"),
                    "full_label": f"{d.strftime('%a, %b %d')}" + (" (Today)" if is_today else ""),
                    "is_today": is_today,
                    "tracked": tracked,
                    "at_least": at_least,
                    "status_label": status_label,
                    "active_seconds": int(round(active_sec)),
                    "uptime_seconds": int(round(uptime_sec)),
                    "active_minutes": round(active_sec / 60.0, 1),
                    "uptime_minutes": round(uptime_sec / 60.0, 1),
                    "active_hours": round(active_sec / 3600.0, 1),
                    "uptime_hours": round(uptime_sec / 3600.0, 1),
                }
            )

        sorted_apps = sorted(app_totals.values(), key=lambda x: x["seconds"], reverse=True)[:top_n]
        top_apps = [
            {
                "exe": item["exe"],
                "name": item["name"],
                "seconds": int(round(item["seconds"])),
                "minutes": round(item["seconds"] / 60.0, 1),
            }
            for item in sorted_apps
            if item["seconds"] >= 1.0
        ]

        today_active_sec = daily_rows.get(today_str, (0.0, 0.0))[0]
        live_uptime_min = max(0, int((time.time() - psutil.boot_time()) // 60))

        return {
            "idle_threshold_min": int(IDLE_THRESHOLD_SECONDS // 60),
            "live_uptime_min": live_uptime_min,
            "screen_time_today_sec": int(round(today_active_sec)),
            "screen_time_today_min": round(today_active_sec / 60.0, 1),
            "weekly_history": weekly_history,
            "top_apps": top_apps,
        }
