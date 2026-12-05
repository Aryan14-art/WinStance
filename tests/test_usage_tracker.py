"""Unit tests for Stage 3 screen time, foreground app tracking, and edge cases."""

from __future__ import annotations

from datetime import date, timedelta
import os
from pathlib import Path
import tempfile
import time
import unittest

import psutil

from backend.usage_tracker import (
    IDLE_THRESHOLD_SECONDS,
    UsageTracker,
    detect_sleep_gap,
)


class UsageTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_usage.db"
        self.tracker = UsageTracker(db_path=self.db_path, seed_boot_uptime=False)

    def tearDown(self) -> None:
        self.tracker.stop()
        self._tmpdir.cleanup()

    def test_idle_threshold_excludes_inactive_time(self) -> None:
        day = date(2026, 12, 5)
        d_str = day.isoformat()

        # Below threshold: counts toward active time, app time, and uptime
        self.tracker.record_tick(
            dt_seconds=30.0,
            idle_seconds=IDLE_THRESHOLD_SECONDS - 1.0,
            locked=False,
            slept=False,
            foreground_app=("Code.exe", "Visual Studio Code"),
            today_str=d_str,
        )
        # At/above 5m idle threshold: counts uptime only, NOT active screen time or app time
        self.tracker.record_tick(
            dt_seconds=45.0,
            idle_seconds=IDLE_THRESHOLD_SECONDS,
            locked=False,
            slept=False,
            foreground_app=("Code.exe", "Visual Studio Code"),
            today_str=d_str,
        )

        snap = self.tracker.get_usage_snapshot(today_override=day)
        today_bar = snap["weekly_history"][-1]
        self.assertEqual(snap["screen_time_today_sec"], 30)
        self.assertEqual(today_bar["active_seconds"], 30)
        self.assertEqual(today_bar["uptime_seconds"], 75)
        self.assertEqual(len(snap["top_apps"]), 1)
        self.assertEqual(snap["top_apps"][0]["seconds"], 30)

    def test_lock_screen_excludes_active_and_app_time(self) -> None:
        day = date(2026, 12, 5)
        d_str = day.isoformat()

        self.tracker.record_tick(
            dt_seconds=20.0,
            idle_seconds=0.0,
            locked=True,
            slept=False,
            foreground_app=("LockApp.exe", "LockApp"),
            today_str=d_str,
        )

        snap = self.tracker.get_usage_snapshot(today_override=day)
        today_bar = snap["weekly_history"][-1]
        self.assertEqual(snap["screen_time_today_sec"], 0)
        self.assertEqual(today_bar["uptime_seconds"], 20)
        self.assertEqual(snap["top_apps"], [])

    def test_sleep_gap_detection_and_exclusion(self) -> None:
        self.assertFalse(detect_sleep_gap(dt_mono=1.0, dt_wall=1.02))
        self.assertTrue(detect_sleep_gap(dt_mono=12.0, dt_wall=12.0))
        self.assertTrue(detect_sleep_gap(dt_mono=1.0, dt_wall=300.0))

        day = date(2026, 12, 5)
        d_str = day.isoformat()
        self.tracker.record_tick(
            dt_seconds=600.0,
            idle_seconds=0.0,
            locked=False,
            slept=True,
            foreground_app=("Code.exe", "Visual Studio Code"),
            today_str=d_str,
        )

        snap = self.tracker.get_usage_snapshot(today_override=day)
        today_bar = snap["weekly_history"][-1]
        self.assertFalse(today_bar["tracked"])
        self.assertEqual(snap["screen_time_today_sec"], 0)
        self.assertEqual(today_bar["uptime_seconds"], 0)
        self.assertEqual(snap["top_apps"], [])

    def test_midnight_date_change_rolls_over_cleanly(self) -> None:
        day1 = date(2026, 12, 5)
        day2 = day1 + timedelta(days=1)

        self.tracker.record_tick(
            dt_seconds=90.0,
            idle_seconds=1.0,
            locked=False,
            slept=False,
            foreground_app=("chrome.exe", "Google Chrome"),
            today_str=day1.isoformat(),
        )
        # Midnight rollover into day2 must flush day1 and start day2 separately
        self.tracker.record_tick(
            dt_seconds=40.0,
            idle_seconds=1.0,
            locked=False,
            slept=False,
            foreground_app=("Code.exe", "Visual Studio Code"),
            today_str=day2.isoformat(),
        )

        snap = self.tracker.get_usage_snapshot(today_override=day2)
        history = snap["weekly_history"]
        self.assertEqual(len(history), 7)
        self.assertEqual(history[-2]["date"], day1.isoformat())
        self.assertTrue(history[-2]["tracked"])
        self.assertEqual(history[-2]["active_seconds"], 90)
        self.assertEqual(history[-1]["date"], day2.isoformat())
        self.assertTrue(history[-1]["tracked"])
        self.assertEqual(history[-1]["active_seconds"], 40)

        # Earlier untracked days in the 7-day window remain marked untracked
        for earlier in history[:-2]:
            self.assertFalse(earlier["tracked"])

        # Today's top apps on day2 only include day2 apps
        self.assertEqual(len(snap["top_apps"]), 1)
        self.assertEqual(snap["top_apps"][0]["exe"], "Code.exe")
        self.assertEqual(snap["top_apps"][0]["seconds"], 40)

    def test_own_process_vs_other_python_and_searchhost(self) -> None:
        own_pid = os.getpid()
        other_pid = own_pid + 9999

        own_exe, own_name = self.tracker.resolve_app_identity(
            own_pid, "python.exe", r"C:\Laptop Manager\.venv\Scripts\python.exe"
        )
        self.assertEqual(own_name, "TUF Laptop Manager")
        self.assertNotEqual(own_exe, "python.exe")

        other_exe, other_name = self.tracker.resolve_app_identity(
            other_pid, "python.exe", ""
        )
        self.assertEqual(other_exe, "python.exe")
        self.assertNotEqual(other_name, "TUF Laptop Manager")

        sh_exe, sh_name = self.tracker.resolve_app_identity(
            other_pid + 1, "SearchHost.exe", ""
        )
        self.assertEqual(sh_exe, "SearchHost.exe")
        self.assertEqual(sh_name, "Windows Search")

    def test_live_uptime_matches_windows_boot_time(self) -> None:
        snap = self.tracker.get_usage_snapshot()
        expected_boot_min = max(0, int((time.time() - psutil.boot_time()) // 60))
        self.assertAlmostEqual(snap["live_uptime_min"], expected_boot_min, delta=1)


if __name__ == "__main__":
    unittest.main()
