"""Unit tests for Phase 3A-2 session history, idle exclusion, video rule, and lock/sleep safety."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import psutil

from backend.usage_tracker import (
    IDLE_THRESHOLD_SECONDS,
    UsageTracker,
    detect_sleep_gap,
)


class FakeClock:
    """Controllable monotonic + wall clock for deterministic tracker simulation."""

    def __init__(self, start_dt: datetime) -> None:
        self.mono = 1000.0
        self.wall = start_dt.timestamp()

    def now(self) -> tuple[float, float]:
        return self.mono, self.wall

    def advance(self, mono_dt: float, wall_dt: float | None = None) -> tuple[float, float]:
        self.mono += mono_dt
        self.wall += mono_dt if wall_dt is None else wall_dt
        return self.mono, self.wall


class UsageTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_usage.db"
        self.clock = FakeClock(datetime(2026, 12, 9, 14, 0, 0))
        self.tracker = UsageTracker(
            db_path=self.db_path,
            seed_boot_uptime=False,
            clock_fn=self.clock.now,
            enable_file_log=False,
        )

    def tearDown(self) -> None:
        if getattr(self, "tracker", None) is not None:
            self.tracker.stop()
        self._tmpdir.cleanup()

    def _prime(self) -> None:
        self.tracker.process_sample(
            now_mono=self.clock.mono,
            now_wall=self.clock.wall,
            idle_sec=0.0,
            locked=False,
            screen_off=False,
            display_required=False,
            fg_exe="Code.exe",
            fg_display="Visual Studio Code",
            fg_minimized=False,
            smtc_sessions=(),
        )

    def _step(
        self,
        seconds: int,
        *,
        dt: float = 1.0,
        idle_start: float = 0.0,
        idle_grows: bool = False,
        locked: bool = False,
        screen_off: bool = False,
        display_required: bool = False,
        fg_exe: str | None = "Code.exe",
        fg_display: str | None = "Visual Studio Code",
        fg_minimized: bool = False,
        smtc_sessions: tuple[tuple[str, str], ...] = (),
        wall_drift_per_step: float = 0.0,
    ) -> None:
        idle = idle_start
        for _ in range(seconds):
            m, w = self.clock.advance(dt, dt + wall_drift_per_step)
            if idle_grows:
                idle += dt
            self.tracker.process_sample(
                now_mono=m,
                now_wall=w,
                idle_sec=idle,
                locked=locked,
                screen_off=screen_off,
                display_required=display_required,
                fg_exe=fg_exe,
                fg_display=fg_display,
                fg_minimized=fg_minimized,
                smtc_sessions=smtc_sessions,
            )

    def test_idle_5m_excludes_whole_stretch_back_to_last_input(self) -> None:
        self._prime()
        # 20s genuine typing
        self._step(20, idle_start=0.0, idle_grows=False)
        # 299s no input -> still under 5m threshold, tentatively kept
        self._step(299, idle_start=0.0, idle_grows=True)
        mid = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(mid["session_total_sec"], 319)

        # Crossing 300s rolls back the entire 300s idle stretch back to last input (keeps 20s)
        self._step(1, idle_start=299.0, idle_grows=True)
        after = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(after["session_total_sec"], 20)
        self.assertEqual(after["app_sum_sec"], 20)
        self.assertEqual(after["hour_sum_sec"], 20)
        self.assertEqual(int(round(after["daily_active_sec"])), 20)

    def test_idle_continues_through_screen_off_at_2m(self) -> None:
        self._prime()
        # 10s typing, then stop input at t=10s; screen stays on for 120s (2m), then screen off for 180s (3m)
        self._step(10, idle_start=0.0, idle_grows=False)
        self._step(120, idle_start=0.0, idle_grows=True, screen_off=False)
        self.assertEqual(self.tracker.get_day_session_summary("2026-12-09")["session_total_sec"], 130)

        # Screen off at 2 minutes of idle: adds 0s while off, then at total 300s removes the 120s earlier counted time
        self._step(180, idle_start=120.0, idle_grows=True, screen_off=True)
        res = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(res["session_total_sec"], 10)
        self.assertEqual(res["app_sum_sec"], 10)
        self.assertEqual(res["hour_sum_sec"], 10)

    def test_idle_continues_through_lock_at_3m(self) -> None:
        self._prime()
        self._step(15, idle_start=0.0, idle_grows=False)
        # 180s (3m) no input unlocked -> then locked for 120s+ (5m total no-input)
        self._step(180, idle_start=0.0, idle_grows=True, locked=False)
        self.assertEqual(self.tracker.get_day_session_summary("2026-12-09")["session_total_sec"], 195)

        self._step(120, idle_start=180.0, idle_grows=True, locked=True)
        res = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(res["session_total_sec"], 15)
        self.assertEqual(res["app_sum_sec"], 15)

    def test_idle_continues_through_sleep_at_4m(self) -> None:
        self._prime()
        self._step(12, idle_start=0.0, idle_grows=False)
        # 240s (4m) no input -> then laptop sleeps 120s -> wakes at 6m total (even with wake key idle=0)
        self._step(240, idle_start=0.0, idle_grows=True)
        self.assertEqual(self.tracker.get_day_session_summary("2026-12-09")["session_total_sec"], 252)

        m, w = self.clock.advance(120.0)  # triggers detect_sleep_gap (dt_mono > 5s)
        self.tracker.process_sample(
            now_mono=m,
            now_wall=w,
            idle_sec=0.0,  # wake button pressed at resume
            locked=False,
            screen_off=False,
            display_required=False,
            fg_exe="Code.exe",
            fg_display="Visual Studio Code",
            fg_minimized=False,
            smtc_sessions=(),
        )
        res = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(res["session_total_sec"], 12)
        # Verify tracker_spans recorded sleep boundary cleanly without filling the 120s sleep gap
        spans = self.tracker._conn.execute("SELECT start_ts, end_ts, end_reason FROM tracker_spans ORDER BY id").fetchall()
        self.assertTrue(any(r[2] == "sleep" for r in spans))

    def test_confirmed_video_chrome_brave_only_and_stop_anchor(self) -> None:
        self._prime()
        # Confirm Brave Playing SMTC + display_required counts as 'video' past 5m idle
        self._step(
            400,
            idle_start=0.0,
            idle_grows=True,
            display_required=True,
            fg_exe="brave.exe",
            fg_display="Brave",
            smtc_sessions=(("Brave", "Playing"),),
        )
        # Edge/VLC do NOT count as video for now; once idle >= 5m (since video stops), Edge time gets excluded
        self._step(
            300,
            idle_start=0.0,
            idle_grows=True,
            display_required=True,
            fg_exe="msedge.exe",
            fg_display="Microsoft Edge",
            smtc_sessions=(("MSEdge", "Playing"),),
        )
        res = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(res["by_type"].get("video", 0), 400)
        # When video stopped at t=400, idle stretch started at video stop (t=400),
        # so reaching t=700 (300s later) removed all 300s of unconfirmed Edge active time!
        self.assertEqual(res["by_type"].get("active", 0), 0)
        self.assertEqual(res["session_total_sec"], 400)

        # Now test: video stops, user moves mouse 60s later -> those 60s are kept; only next 300s idle removed
        self._step(
            60,
            idle_start=0.0,
            idle_grows=False,  # active input during 60s
            display_required=False,
            fg_exe="chrome.exe",
            fg_display="Google Chrome",
            smtc_sessions=(("Chrome", "Paused"),),
        )
        self._step(
            300,
            idle_start=0.0,
            idle_grows=True,
            display_required=False,
            fg_exe="chrome.exe",
            fg_display="Google Chrome",
            smtc_sessions=(("Chrome", "Paused"),),
        )
        res2 = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(res2["by_type"].get("video", 0), 400)
        self.assertEqual(res2["by_type"].get("active", 0), 60)

    def test_lock_screen_excludes_active_and_app_time(self) -> None:
        self._prime()
        self._step(
            20,
            idle_start=0.0,
            idle_grows=False,
            locked=True,
            fg_exe="LockApp.exe",
            fg_display="LockApp",
        )
        snap = self.tracker.get_usage_snapshot(today_override=date(2026, 12, 9))
        today_bar = snap["weekly_history"][-1]
        self.assertEqual(snap["screen_time_today_sec"], 0)
        self.assertEqual(today_bar["uptime_seconds"], 20)
        self.assertEqual(snap["top_apps"], [])

    def test_sleep_gap_detection_and_exclusion(self) -> None:
        self.assertFalse(detect_sleep_gap(dt_mono=1.0, dt_wall=1.02))
        self.assertTrue(detect_sleep_gap(dt_mono=12.0, dt_wall=12.0))
        self.assertTrue(detect_sleep_gap(dt_mono=1.0, dt_wall=300.0))

        self._prime()
        m, w = self.clock.advance(600.0)
        self.tracker.process_sample(
            now_mono=m,
            now_wall=w,
            idle_sec=0.0,
            locked=False,
            screen_off=False,
            display_required=False,
            fg_exe="Code.exe",
            fg_display="Visual Studio Code",
            fg_minimized=False,
            smtc_sessions=(),
            slept_override=True,
        )
        snap = self.tracker.get_usage_snapshot(today_override=date(2026, 12, 9))
        today_bar = snap["weekly_history"][-1]
        self.assertEqual(snap["screen_time_today_sec"], 0)
        self.assertEqual(today_bar["uptime_seconds"], 0)
        self.assertEqual(snap["top_apps"], [])

    def test_hour_and_midnight_split_monotonic_and_exact_day_app_hour_sums(self) -> None:
        self.tracker.stop()
        c = FakeClock(datetime(2026, 12, 9, 23, 58, 30))
        self.tracker = UsageTracker(
            db_path=self.db_path,
            seed_boot_uptime=False,
            clock_fn=c.now,
            enable_file_log=False,
        )
        # Prime at 23:58:30
        self.tracker.process_sample(
            now_mono=c.mono,
            now_wall=c.wall,
            idle_sec=0.0,
            locked=False,
            screen_off=False,
            display_required=False,
            fg_exe="chrome.exe",
            fg_display="Google Chrome",
            fg_minimized=False,
            smtc_sessions=(),
        )
        # 225s across midnight (90s on Dec 9 hour 23 + 135s on Dec 10 hour 0), plus 0.5s wall jump ignored
        for i in range(225):
            drift = 0.2 if i == 10 else 0.0
            m, w = c.advance(1.0, 1.0 + drift)
            self.tracker.process_sample(
                now_mono=m,
                now_wall=w,
                idle_sec=0.0,
                locked=False,
                screen_off=False,
                display_required=(i >= 90),
                fg_exe="chrome.exe",
                fg_display="Google Chrome",
                fg_minimized=False,
                smtc_sessions=(("Chrome", "Playing"),) if i >= 90 else (),
            )

        d1 = self.tracker.get_day_session_summary("2026-12-09")
        d2 = self.tracker.get_day_session_summary("2026-12-10")
        self.assertEqual(d1["session_total_sec"], 90)
        self.assertEqual(d1["app_sum_sec"], 90)
        self.assertEqual(d1["hour_sum_sec"], 90)
        self.assertEqual(d1["by_hour"], {23: 90})

        self.assertEqual(d2["session_total_sec"], 135)
        self.assertEqual(d2["app_sum_sec"], 135)
        self.assertEqual(d2["hour_sum_sec"], 135)
        self.assertEqual(d2["by_hour"], {0: 135})

    def test_crash_loses_at_most_10s_and_never_fills_gap(self) -> None:
        self._prime()
        # Run 25s -> flushes at t=10s and t=20s; last 5s remain buffered
        self._step(25, idle_start=0.0, idle_grows=False)
        # Simulate sudden process crash (close DB + release lock without calling stop())
        self.tracker._conn.close()
        if self.tracker._tracker_lock:
            self.tracker._tracker_lock.release()
            self.tracker._tracker_lock = None
        self.tracker = None  # type: ignore[assignment]

        # Reopen 2 hours later (gap = 7200s must NOT be filled)
        self.clock.advance(7200.0)
        reopened = UsageTracker(
            db_path=self.db_path,
            seed_boot_uptime=False,
            clock_fn=self.clock.now,
            enable_file_log=False,
        )
        try:
            summary = reopened.get_day_session_summary("2026-12-09")
            lost = 25 - summary["session_total_sec"]
            self.assertGreaterEqual(lost, 0)
            self.assertLessEqual(lost, 10)
            self.assertEqual(summary["session_total_sec"], 20)
            spans = reopened._conn.execute("SELECT start_ts, end_ts, end_reason FROM tracker_spans ORDER BY id").fetchall()
            self.assertEqual(spans[0][2], "crash_recovered")
            self.assertEqual(spans[0][1] - spans[0][0], 20)
        finally:
            reopened.stop()

    def test_two_copies_blocked_by_single_tracker_lock(self) -> None:
        with self.assertRaises(RuntimeError):
            UsageTracker(
                db_path=self.db_path,
                seed_boot_uptime=False,
                clock_fn=self.clock.now,
                enable_file_log=False,
                enforce_single_tracker_lock=True,
            )

    def test_uwp_applicationframehost_and_protected_app_unknown(self) -> None:
        own_pid = os.getpid()
        other_pid = own_pid + 9999

        own_exe, own_name = self.tracker.resolve_app_identity(
            own_pid, "python.exe", r"C:\Laptop Manager\.venv\Scripts\python.exe"
        )
        self.assertEqual(own_name, "Laptop Manager")
        self.assertEqual(own_exe, "LaptopManager.exe")

        other_exe, other_name = self.tracker.resolve_app_identity(other_pid, "python.exe", "")
        self.assertEqual(other_exe, "python.exe")
        self.assertNotEqual(other_name, "Laptop Manager")

        sh_exe, sh_name = self.tracker.resolve_app_identity(other_pid + 1, "SearchHost.exe", "")
        self.assertEqual((sh_exe, sh_name), ("SearchHost.exe", "Windows Search"))

        # Test ApplicationFrameHost unwrapping to real child process
        host_proc = MagicMock()
        host_proc.name.return_value = "ApplicationFrameHost.exe"
        child_proc = MagicMock()
        child_proc.name.return_value = "CalculatorApp.exe"
        child_proc.exe.return_value = r"C:\Windows\System32\CalculatorApp.exe"

        with (
            patch("backend.usage_tracker.user32.GetForegroundWindow", return_value=111),
            patch("backend.usage_tracker.user32.IsIconic", return_value=0),
            patch(
                "backend.usage_tracker.user32.GetWindowThreadProcessId",
                side_effect=lambda _h, p_ptr: setattr(p_ptr._obj, "value", 500),
            ),
            patch("backend.usage_tracker._resolve_uwp_child_pids", return_value=[600]),
            patch("backend.usage_tracker.psutil.Process", side_effect=lambda p: host_proc if p == 500 else child_proc),
            patch("backend.usage_tracker._read_exe_display_name", return_value="Calculator"),
        ):
            self.assertEqual(
                self.tracker._get_foreground_app_info(),
                ("CalculatorApp.exe", "Calculator", False),
            )

        # Test OS-protected AccessDenied foreground process -> "Unknown"
        denied_proc = MagicMock()
        denied_proc.name.side_effect = psutil.AccessDenied(pid=700)
        with (
            patch("backend.usage_tracker.user32.GetForegroundWindow", return_value=222),
            patch("backend.usage_tracker.user32.IsIconic", return_value=0),
            patch(
                "backend.usage_tracker.user32.GetWindowThreadProcessId",
                side_effect=lambda _h, p_ptr: setattr(p_ptr._obj, "value", 700),
            ),
            patch("backend.usage_tracker.psutil.Process", return_value=denied_proc),
        ):
            self.assertEqual(
                self.tracker._get_foreground_app_info(),
                ("Unknown", "Unknown", False),
            )

    def test_legacy_migration_preserves_at_least_dec8_diff_and_marks_partial(self) -> None:
        self.tracker.stop()
        legacy_db = Path(self._tmpdir.name) / "legacy.db"
        con = sqlite3.connect(str(legacy_db))
        with con:
            con.execute(
                "CREATE TABLE daily_usage (date TEXT PRIMARY KEY, active_seconds REAL, uptime_seconds REAL, quality TEXT NOT NULL DEFAULT '')"
            )
            con.execute(
                "CREATE TABLE app_usage (date TEXT, exe_name TEXT, display_name TEXT, seconds REAL, PRIMARY KEY (date, exe_name))"
            )
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-05', 13329.559, 16502.36, 'at_least')")
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-06', 18560.690, 45936.294, 'at_least')")
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-08', 22107.720, 23992.688, '')")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-08', 'chrome.exe', 'Google Chrome', 22066.407)")
        con.close()

        c = FakeClock(datetime(2026, 12, 8, 19, 0, 0))
        self.tracker = UsageTracker(
            db_path=legacy_db,
            seed_boot_uptime=False,
            clock_fn=c.now,
            enable_file_log=False,
        )
        # Pre-upgrade Dec 8 untouched (no 'Unknown' created for the 41.313s difference), marked partial
        pre = self.tracker.get_day_session_summary("2026-12-08")
        self.assertTrue(pre["hourly_partial"])
        self.assertEqual(pre["daily_active_sec"], 22107.720)
        unknown_row = self.tracker._conn.execute(
            "SELECT * FROM app_usage WHERE date = '2026-12-08' AND exe_name = 'Unknown'"
        ).fetchone()
        self.assertIsNone(unknown_row)

        snap = self.tracker.get_usage_snapshot(today_override=date(2026, 12, 8))
        by_d = {d["date"]: d for d in snap["weekly_history"]}
        self.assertEqual(by_d["2026-12-05"]["status_label"], "At least")
        self.assertEqual(by_d["2026-12-06"]["status_label"], "At least")
        self.assertTrue(by_d["2026-12-08"]["hourly_partial"])

        # Post-upgrade sessions on Dec 8 satisfy exact session day = apps = hours
        self._prime_on(c, "Code.exe", "Visual Studio Code")
        for _ in range(45):
            m, w = c.advance(1.0)
            self.tracker.process_sample(
                now_mono=m,
                now_wall=w,
                idle_sec=0.0,
                locked=False,
                screen_off=False,
                display_required=False,
                fg_exe="Code.exe",
                fg_display="Visual Studio Code",
                fg_minimized=False,
                smtc_sessions=(),
            )
        post = self.tracker.get_day_session_summary("2026-12-08")
        self.assertEqual(post["session_total_sec"], 45)
        self.assertEqual(post["app_sum_sec"], 45)
        self.assertEqual(post["hour_sum_sec"], 45)

    def _prime_on(self, c: FakeClock, exe: str, disp: str) -> None:
        self.tracker.process_sample(
            now_mono=c.mono,
            now_wall=c.wall,
            idle_sec=0.0,
            locked=False,
            screen_off=False,
            display_required=False,
            fg_exe=exe,
            fg_display=disp,
            fg_minimized=False,
            smtc_sessions=(),
        )

    def test_live_uptime_matches_windows_boot_time(self) -> None:
        snap = self.tracker.get_usage_snapshot()
        expected_boot_min = max(0, int((time.time() - psutil.boot_time()) // 60))
        self.assertAlmostEqual(snap["live_uptime_min"], expected_boot_min, delta=1)

    def test_smtc_refresh_and_real_log_values_for_brave(self) -> None:
        import logging
        from types import SimpleNamespace
        from backend.usage_tracker import InProcessSmtcReader

        # Replay exact real values from tracker.log (01:07:52..01:09:32):
        # disp_req=True, fg=brave.exe, min=False, locked=False, screen_off=False, smtc=[] -> 'active'
        self._prime_on(self.clock, "brave.exe", "Brave Browser")
        self._step(5, fg_exe="brave.exe", fg_display="Brave", display_required=False, smtc_sessions=())
        self._step(15, fg_exe="brave.exe", fg_display="Brave", display_required=True, smtc_sessions=())
        before_smtc = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(before_smtc["by_type"].get("active", 0), 20)
        self.assertEqual(before_smtc["by_type"].get("video", 0), 0)

        # Simulate InProcessSmtcReader starting with 0 sessions, then seeing Brave=Playing on later poll
        reader = InProcessSmtcReader(logging.getLogger("test.smtc"))
        reader._runtime_ready = True

        fake_sess = MagicMock()
        fake_sess.SourceAppUserModelId = "Brave"
        fake_sess.GetPlaybackInfo.return_value = SimpleNamespace(PlaybackStatus="Playing")

        mgr_empty = MagicMock()
        mgr_empty.GetSessions.return_value = []
        mgr_playing = MagicMock()
        mgr_playing.GetSessions.return_value = [fake_sess]

        with patch.object(reader, "_request_manager", side_effect=[mgr_empty, mgr_playing]):
            self.assertEqual(reader.read_sessions(locked=False), ())
            later_smtc = reader.read_sessions(locked=False)
            self.assertEqual(later_smtc, (("Brave", "Playing"),))

        # Feed refreshed SMTC session into tracker -> switches brave.exe to 'video'
        self._step(10, fg_exe="brave.exe", fg_display="Brave", display_required=True, smtc_sessions=later_smtc)
        after_smtc = self.tracker.get_day_session_summary("2026-12-09")
        self.assertEqual(after_smtc["by_type"].get("video", 0), 10)


if __name__ == "__main__":
    unittest.main()
