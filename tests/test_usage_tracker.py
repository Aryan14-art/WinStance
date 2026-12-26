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
            own_pid, "python.exe", r"C:\WinStance\.venv\Scripts\python.exe"
        )
        self.assertEqual(own_name, "WinStance")
        self.assertEqual(own_exe, "WinStance.exe")

        other_exe, other_name = self.tracker.resolve_app_identity(other_pid, "python.exe", "")
        self.assertEqual(other_exe, "python.exe")
        self.assertNotEqual(other_name, "WinStance")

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
            patch("backend.usage_tracker.query_system_process_names", return_value={}),
        ):
            self.assertEqual(
                self.tracker._get_foreground_app_info(),
                ("Unknown", "Protected app (name unavailable)", False),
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

    def _build_phase3b_test_db(self, db_path: Path) -> UsageTracker:
        con = sqlite3.connect(str(db_path))
        with con:
            con.execute(
                "CREATE TABLE daily_usage (date TEXT PRIMARY KEY, active_seconds REAL, uptime_seconds REAL, quality TEXT NOT NULL DEFAULT '')"
            )
            con.execute(
                "CREATE TABLE app_usage (date TEXT, exe_name TEXT, display_name TEXT, seconds REAL, PRIMARY KEY (date, exe_name))"
            )
            # Pre-upgrade days: Dec 5-6 (At least), Dec 7 (normal pre-upgrade)
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-05', 3600.0, 5000.0, 'at_least')")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-05', 'chrome.exe', 'Google Chrome', 2000.0)")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-05', 'main.py', 'Laptop Manager', 1595.0)")
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-06', 7200.0, 9000.0, 'at_least')")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-06', 'brave.exe', 'Brave Browser', 7190.0)")
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-07', 5400.0, 6500.0, '')")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-07', 'Code.exe', 'Visual Studio Code', 5380.0)")
            # Upgrade day Dec 8 legacy portion before upgrade (diff untouched = 40s)
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-08', 10000.0, 12000.0, '')")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-08', 'chrome.exe', 'Google Chrome', 9960.0)")
        con.close()

        c = FakeClock(datetime(2026, 12, 8, 20, 0, 0))
        tr = UsageTracker(db_path=db_path, seed_boot_uptime=False, clock_fn=c.now, enable_file_log=False)
        # Post-upgrade sessions on Dec 8: 600s Code.exe at hour 20
        tr.process_sample(
            now_mono=c.mono, now_wall=c.wall, idle_sec=0.0, locked=False, screen_off=False,
            display_required=False, fg_exe="Code.exe", fg_display="Visual Studio Code",
            fg_minimized=False, smtc_sessions=(),
        )
        for _ in range(600):
            m, w = c.advance(1.0)
            tr.process_sample(
                now_mono=m, now_wall=w, idle_sec=0.0, locked=False, screen_off=False,
                display_required=False, fg_exe="Code.exe", fg_display="Visual Studio Code",
                fg_minimized=False, smtc_sessions=(),
            )
        # Dec 9 sessions: 120s Brave video + 180s Code active in hour 14
        c2 = FakeClock(datetime(2026, 12, 9, 14, 0, 0))
        c2.mono = c.mono + 3600.0
        tr._clock_fn = c2.now
        tr._prev_mono = None
        tr._prev_wall = None
        tr.process_sample(
            now_mono=c2.mono, now_wall=c2.wall, idle_sec=0.0, locked=False, screen_off=False,
            display_required=True, fg_exe="brave.exe", fg_display="Brave Browser",
            fg_minimized=False, smtc_sessions=(("Brave", "Playing"),), slept_override=False,
        )
        for _ in range(120):
            m, w = c2.advance(1.0)
            tr.process_sample(
                now_mono=m, now_wall=w, idle_sec=0.0, locked=False, screen_off=False,
                display_required=True, fg_exe="brave.exe", fg_display="Brave Browser",
                fg_minimized=False, smtc_sessions=(("Brave", "Playing"),), slept_override=False,
            )
        for _ in range(180):
            m, w = c2.advance(1.0)
            tr.process_sample(
                now_mono=m, now_wall=w, idle_sec=0.0, locked=False, screen_off=False,
                display_required=False, fg_exe="Code.exe", fg_display="Visual Studio Code",
                fg_minimized=False, smtc_sessions=(), slept_override=False,
            )
        return tr

    def test_phase3b_day_week_app_views_and_api_accuracy(self) -> None:
        from backend.api import LaptopManagerAPI
        from backend.telemetry import TelemetrySampler

        self.tracker.stop()
        p3_db = Path(self._tmpdir.name) / "phase3b.db"
        tr = self._build_phase3b_test_db(p3_db)
        self.tracker = tr
        today = date(2026, 12, 9)

        # 1. Pre-upgrade Dec 5: At least, no hourly, video Not recorded, untouched app sums
        d5 = tr.get_day_view("2026-12-05", today_override=today)
        self.assertTrue(d5["at_least"])
        self.assertEqual(d5["status_label"], "At least")
        self.assertFalse(d5["has_hourly"])
        self.assertEqual(d5["hourly_note"], "Hourly detail not recorded")
        self.assertFalse(d5["video_recorded"])
        self.assertEqual(d5["video_note"], "Not recorded")
        self.assertEqual(d5["total_seconds"], 3600)
        self.assertEqual(d5["app_sum_seconds"], 3595)  # not forced to match 3600

        # 2. Upgrade day Dec 8: Partial, stored total = 10600, hourly only post-upgrade (600s)
        d8 = tr.get_day_view("2026-12-08", today_override=today)
        self.assertTrue(d8["partial"])
        self.assertEqual(d8["status_label"], "Partial")
        self.assertEqual(d8["total_seconds"], 10600)
        self.assertTrue(d8["has_hourly"])
        self.assertEqual(sum(h["total_seconds"] for h in d8["hours"]), 600)
        self.assertEqual(d8["app_sum_seconds"], 10560)  # preserves pre-upgrade 40s gap

        # 3. Post-upgrade Dec 9 (Today): exact equality + video portion
        d9 = tr.get_day_view("2026-12-09", today_override=today)
        self.assertTrue(d9["is_today"])
        self.assertEqual(d9["status_label"], "In progress")
        self.assertEqual(d9["total_seconds"], 300)
        self.assertEqual(d9["video_seconds"], 120)
        self.assertEqual(sum(h["total_seconds"] for h in d9["hours"]), 300)
        self.assertEqual(d9["app_sum_seconds"], 300)

        # 4. Missing day Dec 4: never shown as zero usage
        d4 = tr.get_day_view("2026-12-04", today_override=today)
        self.assertFalse(d4["tracked"])
        self.assertEqual(d4["status_label"], "No data")

        # 5. Week views: Week 0 (Dec 7-13, exact) vs Week -1 (Nov 30-Dec 6, has 'At least' Dec 5) -> Not comparable
        w0 = tr.get_week_view(0, today_override=today)
        self.assertEqual(w0["tracked_days_count"], 3)
        self.assertEqual(w0["completed_days_count"], 2)
        self.assertEqual(w0["completed_avg_seconds"], (5400 + 10600) // 2)
        self.assertFalse(w0["comparison"]["available"])
        self.assertTrue(w0["comparison"]["not_comparable"])
        self.assertEqual(w0["comparison"]["label"], "Not comparable")
        self.assertIn("At least", w0["comparison"]["reason"])
        self.assertNotIn("delta_avg_seconds", w0["comparison"])
        self.assertNotIn("delta_pct", w0["comparison"])
        self.assertTrue(w0["can_go_prev"])
        self.assertFalse(w0["can_go_next"])

        w_prev = tr.get_week_view(-1, today_override=today)
        self.assertEqual(w_prev["tracked_days_count"], 2)
        self.assertFalse(w_prev["comparison"]["available"])  # Week -2 has 0 data -> no comparison
        self.assertFalse(w_prev["can_go_prev"])
        self.assertTrue(w_prev["can_go_next"])

        # 6. Clickable App history across pre-upgrade & post-upgrade + main.py normalization
        brave_hist = tr.get_app_history("brave.exe", today_override=today)
        self.assertEqual(brave_hist["days_used"], 2)
        by_d_brave = {r["date"]: r for r in brave_hist["history"]}
        self.assertIsNone(by_d_brave["2026-12-06"]["video_seconds"])  # Not recorded pre-upgrade
        self.assertEqual(by_d_brave["2026-12-09"]["video_seconds"], 120)

        lm_hist = tr.get_app_history("WinStance.exe", today_override=today)
        self.assertEqual(lm_hist["total_seconds"], 1595)

        # 7. API delegation smoke test
        class _FrozenDate(date):
            @classmethod
            def today(cls) -> date:
                return today

        tel = TelemetrySampler(10)
        try:
            with patch.dict(os.environ, {"WINSTANCE_DATA_DIR": str(self.db_path.parent)}), patch(
                "backend.usage_tracker.date", _FrozenDate
            ):
                api = LaptopManagerAPI(tel, tr, lambda: None, lambda: None)
                self.assertEqual(api.get_usage_day("2026-12-05")["hourly_note"], "Hourly detail not recorded")
                self.assertEqual(api.get_usage_week(-1)["tracked_days_count"], 2)
                self.assertEqual(api.get_app_history("brave.exe")["days_used"], 2)
        finally:
            tel.stop()

    def test_controller_playing_keeps_user_active_without_kb_mouse(self) -> None:
        import ctypes
        from backend.usage_tracker import ControllerSnapshot, XINPUT_STATE, XInputMonitor

        self.assertEqual(ctypes.sizeof(XINPUT_STATE), 16)
        slot0 = ControllerSnapshot(0, 0, 0, 0, 0, 0, 0)
        mon = XInputMonitor(read_slot_fn=lambda s: slot0 if s == 0 else None, empty_rescan_sec=5.0)
        self.tracker.stop()
        self.tracker = UsageTracker(
            db_path=self.db_path,
            seed_boot_uptime=False,
            clock_fn=self.clock.now,
            enable_file_log=False,
            controller_monitor=mon,
        )
        self._prime()

        kb_idle = 0.0
        for sec in range(320):
            # Simulate 5Hz polling within each 1s interval
            for sub in range(5):
                m, w = self.clock.advance(0.2)
                kb_idle += 0.2
                # Every 3s do a button press, trigger pull, or big stick push
                if sub == 2 and sec % 3 == 0:
                    slot0 = ControllerSnapshot(0x1000, 120, 0, 16000, 0, 0, 0)
                elif sub == 3 and sec % 3 == 0:
                    slot0 = ControllerSnapshot(0, 0, 0, 0, 0, 0, 0)
                mon.poll(m)

            eff_idle = mon.effective_idle_seconds(kb_idle, self.clock.mono)
            self.tracker.process_sample(
                now_mono=self.clock.mono,
                now_wall=self.clock.wall,
                idle_sec=eff_idle,
                locked=False,
                screen_off=False,
                display_required=False,
                fg_exe="eldenring.exe",
                fg_display="Elden Ring",
                fg_minimized=False,
                smtc_sessions=(),
            )

        summary = self.tracker.get_day_session_summary("2026-12-09")
        # Windows KB/mouse was untouched for 320s (>300s), yet controller play kept all 320s active!
        self.assertEqual(summary["session_total_sec"], 320)
        self.assertEqual(summary["by_type"].get("active", 0), 320)

    def test_controller_untouched_does_not_prevent_idle_rollback(self) -> None:
        from backend.usage_tracker import ControllerSnapshot, XInputMonitor

        untouched = ControllerSnapshot(0, 0, 0, 0, 0, 0, 0)
        mon = XInputMonitor(read_slot_fn=lambda s: untouched if s == 0 else None, empty_rescan_sec=5.0)
        self._prime()
        mon.poll(self.clock.mono)
        self.assertIsNone(mon.last_activity_mono)

        kb_idle = 0.0
        for _ in range(305):
            m, w = self.clock.advance(1.0)
            kb_idle += 1.0
            mon.poll(m)
            self.tracker.process_sample(
                now_mono=m, now_wall=w,
                idle_sec=mon.effective_idle_seconds(kb_idle, m),
                locked=False, screen_off=False, display_required=False,
                fg_exe="Code.exe", fg_display="VS Code", fg_minimized=False, smtc_sessions=(),
            )

        self.assertIsNone(mon.last_activity_mono)
        self.assertEqual(self.tracker.get_day_session_summary("2026-12-09")["session_total_sec"], 0)

    def test_controller_drift_inside_and_rim_of_deadzone_ignored(self) -> None:
        from backend.usage_tracker import ControllerSnapshot, XInputMonitor

        seq = [
            ControllerSnapshot(0, 10, 0, 4000, -3500, 2000, -1000),
            ControllerSnapshot(0, 29, 25, -5200, 5800, -6000, 4500),  # inside deadzone (7849/8689)
            ControllerSnapshot(0, 34, 0, 8400, 300, -9100, 200),     # minor rim wobble < 2500 excess & trigger < 12 beyond 30
            ControllerSnapshot(0, 28, 12, 7600, -200, -8500, -100),  # dips back inside deadzone
        ]
        cur = [seq[0]]
        mon = XInputMonitor(read_slot_fn=lambda s: cur[0] if s == 0 else None)
        self._prime()
        mon.poll(self.clock.mono)

        kb_idle = 0.0
        for sec in range(305):
            cur[0] = seq[sec % len(seq)]
            m, w = self.clock.advance(1.0)
            kb_idle += 1.0
            self.assertFalse(mon.poll(m))
            self.tracker.process_sample(
                now_mono=m, now_wall=w,
                idle_sec=mon.effective_idle_seconds(kb_idle, m),
                locked=False, screen_off=False, display_required=False,
                fg_exe="Code.exe", fg_display="VS Code", fg_minimized=False, smtc_sessions=(),
            )

        self.assertIsNone(mon.last_activity_mono)
        self.assertEqual(self.tracker.get_day_session_summary("2026-12-09")["session_total_sec"], 0)

    def test_controller_stuck_button_constant_hold_not_active(self) -> None:
        from backend.usage_tracker import ControllerSnapshot, XInputMonitor

        # Controller connects with a stuck button, trigger, and stick held constantly unchanged
        stuck = ControllerSnapshot(0x1000, 255, 0, 28000, 0, 0, 0)
        mon = XInputMonitor(read_slot_fn=lambda s: stuck if s == 0 else None)
        self._prime()
        mon.poll(self.clock.mono)  # initial connect sets baseline -> no phantom activity
        self.assertIsNone(mon.last_activity_mono)

        kb_idle = 0.0
        for _ in range(305):
            m, w = self.clock.advance(1.0)
            kb_idle += 1.0
            self.assertFalse(mon.poll(m))
            self.tracker.process_sample(
                now_mono=m, now_wall=w,
                idle_sec=mon.effective_idle_seconds(kb_idle, m),
                locked=False, screen_off=False, display_required=False,
                fg_exe="Code.exe", fg_display="VS Code", fg_minimized=False, smtc_sessions=(),
            )

        self.assertIsNone(mon.last_activity_mono)
        self.assertEqual(self.tracker.get_day_session_summary("2026-12-09")["session_total_sec"], 0)

    def test_controller_disconnect_and_empty_slot_rescan_throttle(self) -> None:
        from backend.usage_tracker import ControllerSnapshot, XInputMonitor

        probed_calls: list[int] = []
        slot_state: dict[int, ControllerSnapshot | None] = {0: ControllerSnapshot(0, 0, 0, 0, 0, 0, 0)}

        def reader(s: int):
            probed_calls.append(s)
            return slot_state.get(s)

        mon = XInputMonitor(read_slot_fn=reader, empty_rescan_sec=5.0)
        # First poll at t=1000 checks all 4 empty/active slots -> discovers slot 0
        mon.poll(1000.0)
        self.assertEqual(probed_calls, [0, 1, 2, 3])
        self.assertEqual(mon.connected_count, 1)
        probed_calls.clear()

        # Polls within <5s only check connected slot 0 (empty slots 1,2,3 skipped!)
        slot_state[0] = ControllerSnapshot(0x4000, 0, 0, 0, 0, 0, 0)
        self.assertTrue(mon.poll(1000.2))
        self.assertEqual(probed_calls, [0])
        self.assertEqual(mon.last_activity_mono, 1000.2)
        probed_calls.clear()

        # Slot 0 disconnects -> disconnect must NOT advance last_activity_mono; connected_count drops to 0
        slot_state[0] = None
        self.assertFalse(mon.poll(1002.0))
        self.assertEqual(mon.connected_count, 0)
        self.assertEqual(mon.last_activity_mono, 1000.2)
        probed_calls.clear()

        # Over next <5s with 0 connected slots, ZERO XInput reads occur at 5Hz!
        for dt in (1002.2, 1002.4, 1003.0, 1004.8):
            mon.poll(dt)
        self.assertEqual(probed_calls, [])

        # At t=1005.0 (5s since 1000.0), empty slots 0..3 are scanned again -> reconnects untouched without activity
        slot_state[0] = ControllerSnapshot(0, 0, 0, 0, 0, 0, 0)
        self.assertFalse(mon.poll(1005.0))
        self.assertEqual(probed_calls, [0, 1, 2, 3])
        self.assertEqual(mon.connected_count, 1)
        self.assertEqual(mon.last_activity_mono, 1000.2)

    def test_hidden_desktop_records_nothing_at_all(self) -> None:
        from backend.usage_tracker import can_see_active_input_desktop

        # 1. Mock WinSta0\exebox-XYZ vs active input desktop WinSta0\Default -> cannot see active desktop
        with (
            patch("backend.usage_tracker.user32.GetProcessWindowStation", return_value=100),
            patch("backend.usage_tracker.user32.GetThreadDesktop", return_value=200),
            patch("backend.usage_tracker.user32.OpenInputDesktop", return_value=300),
            patch("backend.usage_tracker.user32.CloseDesktop", return_value=1),
            patch(
                "backend.usage_tracker._get_user_object_name",
                side_effect=lambda h: {100: "WinSta0", 200: "exebox-HIDDEN", 300: "Default"}.get(h),
            ),
        ):
            self.assertFalse(can_see_active_input_desktop())

        # Interactive desktop WinSta0\Default == Default -> visible
        with (
            patch("backend.usage_tracker.user32.GetProcessWindowStation", return_value=100),
            patch("backend.usage_tracker.user32.GetThreadDesktop", return_value=200),
            patch("backend.usage_tracker.user32.OpenInputDesktop", return_value=300),
            patch("backend.usage_tracker.user32.CloseDesktop", return_value=1),
            patch(
                "backend.usage_tracker._get_user_object_name",
                side_effect=lambda h: {100: "WinSta0", 200: "Default", 300: "Default"}.get(h),
            ),
        ):
            self.assertTrue(can_see_active_input_desktop())

        # 2. Tracker launched on a hidden desktop must record ZERO active, video, app, uptime, or span rows
        self.tracker.stop()
        hidden_db = Path(self._tmpdir.name) / "hidden_desktop.db"
        c = FakeClock(datetime(2026, 12, 9, 15, 0, 0))
        hidden_tr = UsageTracker(
            db_path=hidden_db,
            seed_boot_uptime=False,
            clock_fn=c.now,
            enable_file_log=False,
            desktop_visible_fn=lambda: False,
        )
        try:
            for _ in range(30):
                m, w = c.advance(1.0)
                res = hidden_tr.process_sample(
                    now_mono=m,
                    now_wall=w,
                    idle_sec=0.0,
                    locked=False,
                    screen_off=False,
                    display_required=True,
                    fg_exe="Unknown",
                    fg_display="Unknown",
                    fg_minimized=False,
                    smtc_sessions=(),
                    desktop_visible=False,
                )
                self.assertEqual(res["state"], "hidden_desktop")

            # Also verify _run_loop when desktop_visible_fn returns False creates 0 rows and 0 spans
            hidden_tr._flush_locked(now_wall=c.wall)
            self.assertEqual(hidden_tr._conn.execute("SELECT COUNT(*) FROM daily_usage").fetchone()[0], 0)
            self.assertEqual(hidden_tr._conn.execute("SELECT COUNT(*) FROM app_usage").fetchone()[0], 0)
            self.assertEqual(hidden_tr._conn.execute("SELECT COUNT(*) FROM usage_sessions").fetchone()[0], 0)
            self.assertEqual(hidden_tr._conn.execute("SELECT COUNT(*) FROM tracker_spans").fetchone()[0], 0)

            # And _run_loop thread start while hidden opens 0 spans and writes 0 rows
            with (
                patch("backend.usage_tracker.is_workstation_locked", return_value=False),
                patch("backend.usage_tracker.get_idle_seconds", return_value=0.0),
                patch("backend.usage_tracker.read_display_required", return_value=(True, 0, False)),
            ):
                hidden_tr.start()
                time.sleep(0.35)
                hidden_tr.stop()
                hidden_tr = None  # already stopped

            ro = sqlite3.connect(f"{hidden_db.as_uri()}?mode=ro", uri=True)
            try:
                self.assertEqual(ro.execute("SELECT COUNT(*) FROM daily_usage").fetchone()[0], 0)
                self.assertEqual(ro.execute("SELECT COUNT(*) FROM app_usage").fetchone()[0], 0)
                self.assertEqual(ro.execute("SELECT COUNT(*) FROM usage_sessions").fetchone()[0], 0)
                self.assertEqual(ro.execute("SELECT COUNT(*) FROM tracker_spans").fetchone()[0], 0)
            finally:
                ro.close()
        finally:
            if hidden_tr is not None:
                hidden_tr.stop()

    def test_access_denied_foreground_app_resolved_via_telemetry_process_list(self) -> None:
        # When psutil.Process raises AccessDenied (e.g. elevated app), resolve via NtQuerySystemInformation without admin
        denied_proc = MagicMock()
        denied_proc.name.side_effect = psutil.AccessDenied(pid=701)
        with (
            patch("backend.usage_tracker.user32.GetForegroundWindow", return_value=333),
            patch("backend.usage_tracker.user32.IsIconic", return_value=0),
            patch(
                "backend.usage_tracker.user32.GetWindowThreadProcessId",
                side_effect=lambda _h, p_ptr: setattr(p_ptr._obj, "value", 701),
            ),
            patch("backend.usage_tracker.psutil.Process", return_value=denied_proc),
            patch("backend.usage_tracker.query_system_process_names", return_value={701: "ElevatedAdminApp.exe"}),
        ):
            self.assertEqual(
                self.tracker._get_foreground_app_info(),
                ("ElevatedAdminApp.exe", "ElevatedAdminApp", False),
            )

        # Also when proc.name() works but proc.exe() raises AccessDenied, keep exe_name instead of falling back to Unknown
        half_denied = MagicMock()
        half_denied.name.return_value = "SearchHost.exe"
        half_denied.exe.side_effect = psutil.AccessDenied(pid=702)
        with (
            patch("backend.usage_tracker.user32.GetForegroundWindow", return_value=334),
            patch("backend.usage_tracker.user32.IsIconic", return_value=0),
            patch(
                "backend.usage_tracker.user32.GetWindowThreadProcessId",
                side_effect=lambda _h, p_ptr: setattr(p_ptr._obj, "value", 702),
            ),
            patch("backend.usage_tracker.psutil.Process", return_value=half_denied),
        ):
            self.assertEqual(
                self.tracker._get_foreground_app_info(),
                ("SearchHost.exe", "Windows Search", False),
            )

    def test_week_comparison_exact_vs_at_least_reason(self) -> None:
        self.tracker.stop()
        cmp_db = Path(self._tmpdir.name) / "cmp.db"
        tr = UsageTracker(db_path=cmp_db, seed_boot_uptime=False, enable_file_log=False)
        try:
            with tr._conn:
                # Week -2 (Nov 23-29): exact completed days (no at_least)
                tr._conn.execute("INSERT INTO daily_usage VALUES ('2026-11-24', 3600.0, 4000.0, '', 1)")
                # Week -1 (Nov 30-Dec 6): exact completed days (no at_least)
                tr._conn.execute("INSERT INTO daily_usage VALUES ('2026-12-01', 7200.0, 8000.0, '', 1)")
                # Week 0 (Dec 7-13): contains an at_least day
                tr._conn.execute("INSERT INTO daily_usage VALUES ('2026-12-07', 5000.0, 6000.0, 'at_least', 1)")

            today = date(2026, 12, 9)
            w_exact = tr.get_week_view(-1, today_override=today)
            self.assertTrue(w_exact["comparison"]["available"])
            self.assertFalse(w_exact["comparison"]["not_comparable"])
            self.assertEqual(w_exact["comparison"]["delta_avg_seconds"], 3600)
            self.assertEqual(w_exact["comparison"]["delta_pct"], 100.0)

            w_cur = tr.get_week_view(0, today_override=today)
            self.assertFalse(w_cur["comparison"]["available"])
            self.assertTrue(w_cur["comparison"]["not_comparable"])
            self.assertEqual(w_cur["comparison"]["label"], "Not comparable")
            self.assertIn("Current week contains 'At least' days", w_cur["comparison"]["reason"])
            self.assertNotIn("delta_avg_seconds", w_cur["comparison"])
        finally:
            tr.stop()

    def test_unattributed_migration_idempotent_and_protected_app_ui(self) -> None:
        from backend.usage_tracker import (
            HIDDEN_DESKTOP_UNKNOWN_SPANS,
            PROTECTED_APP_DISPLAY,
            UNATTRIBUTED_EXE,
            UNATTRIBUTED_NOTE,
            migrate_hidden_desktop_unattributed,
        )

        self.tracker.stop()
        mig_db = Path(self._tmpdir.name) / "unattributed_test.db"
        con = sqlite3.connect(str(mig_db))
        with con:
            con.execute(
                "CREATE TABLE daily_usage (date TEXT PRIMARY KEY, active_seconds REAL, uptime_seconds REAL, quality TEXT NOT NULL DEFAULT '', hourly_partial INTEGER NOT NULL DEFAULT 0)"
            )
            con.execute(
                "CREATE TABLE app_usage (date TEXT, exe_name TEXT, display_name TEXT, seconds REAL, PRIMARY KEY (date, exe_name))"
            )
            con.execute(
                "CREATE TABLE usage_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, hour INTEGER NOT NULL, exe_name TEXT NOT NULL, display_name TEXT NOT NULL, session_type TEXT NOT NULL DEFAULT 'active', start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, duration_sec INTEGER NOT NULL)"
            )
            con.execute(
                "CREATE TABLE tracker_spans (id INTEGER PRIMARY KEY AUTOINCREMENT, start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, end_reason TEXT NOT NULL DEFAULT 'stopped')"
            )
            con.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            con.execute("INSERT INTO schema_meta VALUES ('phase3a2_upgrade_day', '2026-12-08')")
            con.execute("INSERT INTO schema_meta VALUES ('phase3a2_upgraded_at', '1796740320')")

            con.execute("INSERT INTO daily_usage VALUES ('2026-12-08', 26947.408, 30371.861, '', 1)")
            con.execute("INSERT INTO daily_usage VALUES ('2026-12-09', 19695.0, 21804.488, '', 0)")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-08', 'chrome.exe', 'Google Chrome', 22196.095)")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-08', 'Unknown', 'Unknown', 4710.0)")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-09', 'chrome.exe', 'Google Chrome', 18762.0)")
            con.execute("INSERT INTO app_usage VALUES ('2026-12-09', 'Unknown', 'Unknown', 933.0)")

            # Hidden-desktop Unknown sessions across the 3 exact spans
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-08', 20, 'Unknown', 'Unknown', 'active', 1796740388, 1796745098, 4710)")
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-09', 1, 'Unknown', 'Unknown', 'active', 1796758433, 1796758593, 160)")
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-09', 1, 'Unknown', 'Unknown', 'active', 1796760675, 1796761445, 770)")
            # Real-desktop 1s rows MUST stay untouched as Unknown
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-09', 1, 'Unknown', 'Unknown', 'active', 1796759170, 1796759171, 1)")
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-09', 10, 'Unknown', 'Unknown', 'active', 1796793878, 1796793879, 1)")
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-09', 14, 'Unknown', 'Unknown', 'active', 1796805846, 1796805847, 1)")
            con.execute("INSERT INTO usage_sessions (date, hour, exe_name, display_name, session_type, start_ts, end_ts, duration_sec) VALUES ('2026-12-09', 14, 'chrome.exe', 'Google Chrome', 'active', 1796806000, 1796824762, 18762)")
        con.close()

        tr = UsageTracker(db_path=mig_db, seed_boot_uptime=False, enable_file_log=False)
        try:
            # Verify second migration run changes nothing
            second_res = migrate_hidden_desktop_unattributed(tr._conn, HIDDEN_DESKTOP_UNKNOWN_SPANS)
            self.assertFalse(second_res["migrated"])

            # Verify totals unchanged to the second
            d8 = tr.get_day_view("2026-12-08", today_override=date(2026, 12, 9))
            d9 = tr.get_day_view("2026-12-09", today_override=date(2026, 12, 9))
            self.assertEqual(d8["total_seconds"], 26947)
            self.assertEqual(d8["app_sum_seconds"], 26906)
            self.assertEqual(d9["total_seconds"], 19695)
            self.assertEqual(d9["app_sum_seconds"], 19695)

            d8_unattr = next(a for a in d8["apps"] if a["exe"] == UNATTRIBUTED_EXE)
            self.assertEqual(d8_unattr["seconds"], 4710)
            self.assertTrue(d8_unattr["is_unattributed"])
            self.assertEqual(d8_unattr["note"], UNATTRIBUTED_NOTE)
            self.assertFalse(any(a["exe"] == "Unknown" for a in d8["apps"]))

            d9_unattr = next(a for a in d9["apps"] if a["exe"] == UNATTRIBUTED_EXE)
            d9_unk = next(a for a in d9["apps"] if a["exe"] == "Unknown")
            self.assertEqual(d9_unattr["seconds"], 930)
            self.assertEqual(d9_unk["seconds"], 3)
            self.assertEqual(d9_unk["name"], PROTECTED_APP_DISPLAY)

            wk = tr.get_week_view(0, today_override=date(2026, 12, 9))
            wk_unattr = next(a for a in wk["top_apps"] if a["exe"] == UNATTRIBUTED_EXE)
            self.assertEqual(wk_unattr["seconds"], 5640)
            self.assertTrue(wk_unattr["is_unattributed"])
        finally:
            tr.stop()

        js = Path("ui/app.js").read_text(encoding="utf-8")
        self.assertIn("app-row-unattributed", js)
        self.assertIn("Time recorded while no app could be identified", js)

    def test_configurable_idle_threshold_and_csv_export(self) -> None:
        import csv

        # 2-minute custom idle threshold triggers rollback at 120s instead of 300s
        self.tracker.set_idle_threshold_minutes(2)
        c = FakeClock(datetime(2026, 12, 10, 11, 0, 0))
        self.tracker._clock_fn = c.now
        self.tracker._prev_mono = None
        self.tracker._prev_wall = None

        # Active for 5 seconds, then idle for 125 seconds (>2m cutoff)
        for sec in range(131):
            idle = 0.0 if sec < 5 else float(sec - 4)
            m, w = c.advance(1.0)
            self.tracker.process_sample(
                now_mono=m, now_wall=w, idle_sec=idle, locked=False, screen_off=False,
                display_required=False, fg_exe="code.exe", fg_display="Visual Studio Code",
                fg_minimized=False, smtc_sessions=(), slept_override=False,
            )

        dv = self.tracker.get_day_view("2026-12-10", today_override=date(2026, 12, 10))
        self.assertLessEqual(dv["total_seconds"], 6)
        self.assertGreaterEqual(dv["total_seconds"], 4)

        csv_out = Path(self._tmpdir.name) / "usage_export.csv"
        res = self.tracker.export_usage_csv(csv_out, today_override=date(2026, 12, 10))
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["rows"], 1)
        with csv_out.open("r", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(rows[0]["date"], "2026-12-10")
        self.assertEqual(rows[0]["app_exe"], "code.exe")

    def test_run_loop_exception_logged_and_thread_keeps_running(self) -> None:
        clock = FakeClock(datetime(2026, 12, 11, 10, 0, 0))

        def _tick_clock() -> tuple[float, float]:
            return clock.advance(0.6)

        with tempfile.TemporaryDirectory() as td:
            tr = UsageTracker(
                db_path=Path(td) / "loop_err.db",
                seed_boot_uptime=False,
                clock_fn=_tick_clock,
                enable_file_log=True,
                desktop_visible_fn=lambda: True,
            )
            calls = {"n": 0}
            seen_after_err = []

            def _flaky_fg():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("boom once")
                seen_after_err.append(calls["n"])
                return ("code.exe", "Visual Studio Code", False)

            fake_watcher = MagicMock()
            fake_watcher.screen_off = False
            fake_watcher.pop_sleep_event.return_value = False
            fake_smtc = MagicMock()
            fake_smtc.read_sessions.return_value = ()
            fake_smtc.ready = True
            fake_smtc.last_error = None

            with (
                patch("backend.usage_tracker.XINPUT_POLL_INTERVAL_SECONDS", 0.02),
                patch("backend.usage_tracker.InProcessSmtcReader", return_value=fake_smtc),
                patch("backend.usage_tracker._DisplayPowerWatcher", return_value=fake_watcher),
                patch("backend.usage_tracker.is_workstation_locked", return_value=False),
                patch("backend.usage_tracker.get_idle_seconds", return_value=0.0),
                patch("backend.usage_tracker.read_display_required", return_value=(True, 0, False)),
                patch.object(tr, "_get_foreground_app_info", side_effect=_flaky_fg),
            ):
                tr.start()
                try:
                    deadline = time.monotonic() + 2.0
                    while len(seen_after_err) < 2 and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertIsNotNone(tr._thread)
                    assert tr._thread is not None
                    self.assertTrue(tr._thread.is_alive())
                    self.assertGreaterEqual(len(seen_after_err), 2)
                finally:
                    tr.stop()

            log_path = Path(td) / "logs" / "tracker.log"
            self.assertTrue(log_path.exists())
            self.assertIn("boom once", log_path.read_text(encoding="utf-8"))

    def test_get_usage_snapshot_does_not_write_db_and_includes_pending_seconds(self) -> None:
        clock = FakeClock(datetime(2026, 12, 12, 14, 0, 0))
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "snap_nowrite.db"
            tr = UsageTracker(
                db_path=db_path,
                seed_boot_uptime=False,
                clock_fn=clock.now,
                enable_file_log=False,
            )
            try:
                with tr._lock:
                    tr._open_span_locked(clock.wall)
                # Prime and step 4 active seconds (< 10s FLUSH_INTERVAL_SECONDS -> buffered in memory)
                tr.process_sample(
                    now_mono=clock.mono,
                    now_wall=clock.wall,
                    idle_sec=0.0,
                    locked=False,
                    screen_off=False,
                    display_required=False,
                    fg_exe="code.exe",
                    fg_display="Visual Studio Code",
                    fg_minimized=False,
                    smtc_sessions=(),
                )
                for _ in range(4):
                    m, w = clock.advance(1.0)
                    tr.process_sample(
                        now_mono=m,
                        now_wall=w,
                        idle_sec=0.0,
                        locked=False,
                        screen_off=False,
                        display_required=False,
                        fg_exe="code.exe",
                        fg_display="Visual Studio Code",
                        fg_minimized=False,
                        smtc_sessions=(),
                    )

                changes_before = tr._conn.total_changes
                for _ in range(5):
                    snap = tr.get_usage_snapshot(today_override=date(2026, 12, 12))
                changes_after = tr._conn.total_changes

                self.assertEqual(changes_after, changes_before)
                self.assertEqual(snap["screen_time_today_sec"], 4)
                apps = {a["exe"]: a["seconds"] for a in snap["top_apps"]}
                self.assertEqual(apps.get("code.exe"), 4)
            finally:
                tr.stop()

    def test_export_usage_csv_neutralizes_formula_injection_cells(self) -> None:
        import csv

        clock = FakeClock(datetime(2026, 12, 12, 10, 0, 0))
        with tempfile.TemporaryDirectory() as tmp:
            tr = UsageTracker(
                db_path=Path(tmp) / "csv_safe.db",
                seed_boot_uptime=False,
                clock_fn=clock.now,
                enable_file_log=False,
            )
            try:
                with tr._lock:
                    tr._open_span_locked(clock.wall)
                cases = [
                    ("=cmd|' /C calc'!A0.exe", '=HYPERLINK("http://bad", "Click")'),
                    ("+evil.exe", "@SUM(A1:A2)"),
                    ("-flag.exe", "  \t=1+1"),
                ]
                tr.process_sample(
                    now_mono=clock.mono,
                    now_wall=clock.wall,
                    idle_sec=0.0,
                    locked=False,
                    screen_off=False,
                    display_required=False,
                    fg_exe="init.exe",
                    fg_display="Init",
                    fg_minimized=False,
                    smtc_sessions=(),
                )
                for exe, name in cases:
                    m, w = clock.advance(1.0)
                    tr.process_sample(
                        now_mono=m,
                        now_wall=w,
                        idle_sec=0.0,
                        locked=False,
                        screen_off=False,
                        display_required=False,
                        fg_exe=exe,
                        fg_display=name,
                        fg_minimized=False,
                        smtc_sessions=(),
                    )
                m, w = clock.advance(1.0)
                tr.process_sample(
                    now_mono=m,
                    now_wall=w,
                    idle_sec=0.0,
                    locked=False,
                    screen_off=False,
                    display_required=False,
                    fg_exe="code.exe",
                    fg_display="Code",
                    fg_minimized=False,
                    smtc_sessions=(),
                )
                with tr._lock:
                    tr._flush_locked()

                out_csv = Path(tmp) / "usage.csv"
                tr.export_usage_csv(out_csv, today_override=date(2026, 12, 13))
                with out_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                    rows = list(csv.reader(fh))
                by_prefix = {row[4]: row[5] for row in rows[1:]}
                for exe, name in cases:
                    self.assertIn(f"'{exe}", by_prefix)
                    self.assertEqual(by_prefix[f"'{exe}"], f"'{name}")
                self.assertEqual(by_prefix.get("code.exe"), "Code")
            finally:
                tr.stop()


if __name__ == "__main__":
    unittest.main()
