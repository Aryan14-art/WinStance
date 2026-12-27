"""Tests for Stage 5 window maximise/restore, taskbar exclusion, DPI scaling, and theme invariants."""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from backend.config import APP_VERSION, DEFAULT_HEIGHT, DEFAULT_WIDTH, MIN_HEIGHT, MIN_WIDTH
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker
from backend.win32_helpers import (
    SWP_NOACTIVATE,
    SWP_NOZORDER,
    SWP_NOSIZE,
    cancel_native_drag,
    clamp_window_position,
    start_native_drag,
)
from main import AppRuntime


class WindowAndThemeTests(unittest.TestCase):
    def test_default_compact_and_min_sizes(self) -> None:
        self.assertEqual((DEFAULT_WIDTH, DEFAULT_HEIGHT), (780, 540))
        self.assertLessEqual(MIN_WIDTH, 500)  # Allows resizing into narrow 1-column view
        self.assertLessEqual(MIN_HEIGHT, 500)

    def test_maximize_uses_work_area_and_restore_returns_previous_bounds(self) -> None:
        import tempfile

        telemetry = TelemetrySampler(10)
        with tempfile.TemporaryDirectory() as td:
            usage = UsageTracker(db_path=Path(td) / "test_win_tmp.db", seed_boot_uptime=False)
            guard = MagicMock()
            try:
                rt = AppRuntime(False, guard, telemetry, usage)
                rt.hwnd = 12345
                rt.window = MagicMock()

                # Simulate 1920x1080 monitor with 48px taskbar -> rcWork = (0, 0, 1920, 1032) at 125% (scale=1.25)
                saved_calls: list[tuple[int, int, int, int]] = []

                def fake_set_bounds(_hwnd: int, x: int, y: int, w: int, h: int) -> None:
                    saved_calls.append((x, y, w, h))

                with (
                    patch("main.get_window_bounds_logical", return_value=(120, 80, 780, 540)),
                    patch("main.get_monitor_work_area_physical", return_value=(0, 0, 1920, 1032)),
                    patch("main.get_hwnd_scale", return_value=1.25),
                    patch("main.set_window_bounds_physical", side_effect=fake_set_bounds),
                    patch("main.clamp_window_position", side_effect=lambda x, y, w, h: (x, y)),
                    patch("main.save_settings"),
                ):
                    # Maximise: must fill rcWork (excluding 48px taskbar), NOT full 1080 height
                    is_max = rt.toggle_maximize()
                    self.assertTrue(is_max)
                    self.assertEqual(saved_calls[-1], (0, 0, 1920, 1032))

                    # Restore: must return to previous compact size & position scaled by 1.25
                    is_max_after = rt.toggle_maximize()
                    self.assertFalse(is_max_after)
                    self.assertEqual(
                        saved_calls[-1],
                        (int(round(120 * 1.25)), int(round(80 * 1.25)), int(round(780 * 1.25)), int(round(540 * 1.25))),
                    )
            finally:
                telemetry.stop()
                usage.stop()

    def test_clamp_position_respects_100_125_150_scaling(self) -> None:
        import ctypes

        def fake_get_monitor_info(_hmon: int, info_ptr: object) -> int:
            info = ctypes.cast(info_ptr, ctypes.POINTER(type(ctypes.c_int())))
            # Access real MONITORINFO via byref's _obj
            obj = info_ptr._obj  # type: ignore[attr-defined]
            obj.rcWork.left = 0
            obj.rcWork.top = 0
            obj.rcWork.right = 1920
            obj.rcWork.bottom = 1032
            return 1

        for scale in (1.0, 1.25, 1.5):
            dpi = int(96 * scale)
            with (
                patch("backend.win32_helpers.user32.GetDpiForSystem", return_value=dpi),
                patch("backend.win32_helpers.user32.MonitorFromPoint", return_value=1),
                patch("backend.win32_helpers.user32.GetMonitorInfoW", side_effect=fake_get_monitor_info),
                patch("backend.win32_helpers.shcore.GetDpiForMonitor", return_value=1),
            ):
                x, y = clamp_window_position(5000, 5000, 780, 540)
                expected_max_x = int(1920 / scale) - 780
                expected_max_y = int(1032 / scale) - 540
                self.assertEqual((x, y), (expected_max_x, expected_max_y))

    def test_black_metal_red_css_variables_and_no_asus_tuf_rog_branding_in_ui(self) -> None:
        css = Path("ui/styles.css").read_text(encoding="utf-8")
        html = Path("ui/index.html").read_text(encoding="utf-8")

        self.assertIn("--bg-app: #0B0B0D;", css)
        self.assertIn("--bg-card: #16171A;", css)
        self.assertIn("--bg-raised: #1F2024;", css)
        self.assertIn("--border-color: #2C2E33;", css)
        self.assertIn("--accent: #E5233D;", css)
        self.assertIn("--graph-line: #FF3B52;", css)
        self.assertIn("--text-primary: #F3F3F4;", css)
        self.assertIn("--text-secondary: #A6A8AD;", css)
        self.assertIn("--radius-card: 12px;", css)

        for brand in ("Armoury", "ROG", "ASUS", "TUF"):
            self.assertNotIn(brand, html)

        # Phase 3B review: dark color-scheme + full dark scrollbar styling + shared bar chart grid baselines
        self.assertIn("color-scheme: dark;", css)
        self.assertIn("*::-webkit-scrollbar", css)
        self.assertIn("*::-webkit-scrollbar-track", css)
        self.assertIn("*::-webkit-scrollbar-thumb", css)
        self.assertIn("grid-template-rows: 15px minmax(88px, 1fr) 15px 13px;", css)
        self.assertIn("grid-template-rows: minmax(100px, 1fr) 14px;", css)

    def test_top_processes_is_view_only_and_maps_names_up_to_10(self) -> None:
        import os
        from types import SimpleNamespace

        telemetry = TelemetrySampler(10)
        try:
            snap = telemetry.get_snapshot()
            procs = snap["overview"]["top_processes"]
            self.assertIn("by_cpu", procs)
            self.assertIn("by_memory", procs)
            self.assertLessEqual(len(procs["by_cpu"]), 10)
            self.assertLessEqual(len(procs["by_memory"]), 10)
            src = Path("backend/telemetry.py").read_text(encoding="utf-8")
            self.assertNotIn(".kill(", src)
            self.assertNotIn(".terminate(", src)

            own_proc = MagicMock()
            own_proc.pid = os.getpid()
            own_proc.info = {"pid": os.getpid(), "name": "python.exe", "memory_info": SimpleNamespace(rss=50 * 1024 * 1024)}
            own_proc.cpu_percent.return_value = 4.0

            other_proc = MagicMock()
            other_proc.pid = os.getpid() + 5000
            other_proc.info = {"pid": os.getpid() + 5000, "name": "python.exe", "memory_info": SimpleNamespace(rss=20 * 1024 * 1024)}
            other_proc.cpu_percent.return_value = 2.0

            memcomp_proc = MagicMock()
            memcomp_proc.pid = os.getpid() + 5001
            memcomp_proc.info = {"pid": os.getpid() + 5001, "name": "MemCompression", "memory_info": SimpleNamespace(rss=120 * 1024 * 1024)}
            memcomp_proc.cpu_percent.return_value = 1.0

            with patch(
                "backend.telemetry.TelemetrySampler._query_processes_snapshot",
                return_value=None,
            ), patch("backend.telemetry.psutil.process_iter", return_value=[own_proc, other_proc, memcomp_proc]):
                telemetry._proc_cache.clear()
                telemetry._read_top_processes(limit=10)
                res = telemetry._read_top_processes(limit=10)
                names = [p["name"] for p in res["by_memory"]]
                self.assertIn("WinStance", names)
                self.assertIn("python.exe", names)
                self.assertIn("Memory Compression", names)

            # Fast Win32 NtQuerySystemInformation path: includes System PID 4, skips Idle PID 0, groups duplicates
            sample_rows = [
                (0, "System Idle Process", 0, 90_000_000),
                (4, "System", 8 * 1024 * 1024, 1_500_000),
                (os.getpid(), "python.exe", 50 * 1024 * 1024, 1_000_000),
                (os.getpid() + 5000, "python.exe", 20 * 1024 * 1024, 500_000),
                (os.getpid() + 5002, "python.exe", 30 * 1024 * 1024, 600_000),
                (os.getpid() + 5001, "MemCompression", 120 * 1024 * 1024, 2_000_000),
            ]
            with patch("backend.telemetry.TelemetrySampler._query_processes_snapshot", return_value=sample_rows):
                telemetry._proc_cpu_prev.clear()
                res_nt = telemetry._read_top_processes(limit=10)
                nt_names = [p["name"] for p in res_nt["by_memory"]]
                self.assertNotIn("System Idle Process", nt_names)
                self.assertIn("System", nt_names)
                self.assertIn("WinStance", nt_names)
                self.assertIn("python.exe (2)", nt_names)
                self.assertIn("Memory Compression", nt_names)
                py_row = next(p for p in res_nt["by_memory"] if p["name"] == "python.exe (2)")
                self.assertAlmostEqual(py_row["mem_mb"], 50.0, places=1)
        finally:
            telemetry.stop()

    def test_native_drag_exits_immediately_when_button_not_pressed(self) -> None:
        on_end = MagicMock()
        with (
            patch("backend.win32_helpers.user32.IsWindow", return_value=1),
            patch("backend.win32_helpers.user32.GetSystemMetrics", return_value=0),
            patch("backend.win32_helpers.user32.GetAsyncKeyState", return_value=0),
            patch("backend.win32_helpers.user32.SetWindowPos") as mock_swp,
        ):
            t = start_native_drag(12345, on_drag_end=on_end)
            self.assertIsNone(t)
            mock_swp.assert_not_called()
            on_end.assert_not_called()

    def test_native_drag_tracks_live_cursor_and_saves_once(self) -> None:
        cursor_seq = iter([(100, 100), (185, 60), (185, 60), (185, 60)])
        key_seq = iter([0x8000, 0x8000, 0x8000, 0])
        moves: list[tuple[int, int, int]] = []
        on_end = MagicMock()

        def fake_get_cursor(pt_ptr: object) -> int:
            pt = pt_ptr._obj  # type: ignore[attr-defined]
            x, y = next(cursor_seq, (185, 60))
            pt.x, pt.y = x, y
            return 1

        def fake_swp(hwnd: int, _after: int, x: int, y: int, _cx: int, _cy: int, flags: int) -> int:
            moves.append((x, y, flags))
            return 1

        def fake_metrics(idx: int) -> int:
            return 0  # SM_SWAPBUTTON=0, SM_YVIRTUALSCREEN=0

        with (
            patch("backend.win32_helpers.user32.IsWindow", return_value=1),
            patch("backend.win32_helpers.user32.GetSystemMetrics", side_effect=fake_metrics),
            patch("backend.win32_helpers.user32.GetAsyncKeyState", side_effect=lambda _vk: next(key_seq, 0)),
            patch("backend.win32_helpers.user32.GetCursorPos", side_effect=fake_get_cursor),
            patch("backend.win32_helpers.get_window_rect", return_value=(200, 150, 980, 690)),
            patch("backend.win32_helpers.user32.SetWindowPos", side_effect=fake_swp),
            patch("backend.win32_helpers.dwmapi.DwmFlush", return_value=0),
        ):
            t = start_native_drag(12345, on_drag_end=on_end)
            self.assertIsNotNone(t)
            assert t is not None
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(moves[0], (285, 110, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE))
            on_end.assert_called_once()
        cancel_native_drag()

    def test_unified_data_dir_and_legacy_migration(self) -> None:
        import os
        import sqlite3
        import tempfile
        import backend.config as cfg

        with tempfile.TemporaryDirectory() as td:
            saved_w = os.environ.pop("WINSTANCE_DATA_DIR", None)
            saved_l = os.environ.pop("LAPTOP_MANAGER_DATA_DIR", None)
            try:
                # Seed legacy %LOCALAPPDATA%\LaptopManager data and verify one-time safe copy to WinStance
                legacy_dir = Path(td) / "LaptopManager"
                legacy_dir.mkdir(parents=True, exist_ok=True)
                legacy_db = legacy_dir / "usage.db"
                con = sqlite3.connect(str(legacy_db))
                with con:
                    con.execute("CREATE TABLE daily_usage (date TEXT PRIMARY KEY, active_seconds REAL)")
                    con.execute("INSERT INTO daily_usage VALUES ('2026-12-08', 1234.0)")
                con.close()
                (legacy_dir / "settings.json").write_text('{"theme": "light"}', encoding="utf-8")

                with patch.dict(os.environ, {"LOCALAPPDATA": td}):
                    expected = Path(td) / "WinStance"
                    self.assertEqual(cfg.get_data_dir(), expected)
                    self.assertTrue((expected / "usage.db").exists())
                    self.assertTrue((expected / "settings.json").exists())
                    self.assertTrue(legacy_db.exists())
            finally:
                if saved_w is not None:
                    os.environ["WINSTANCE_DATA_DIR"] = saved_w
                if saved_l is not None:
                    os.environ["LAPTOP_MANAGER_DATA_DIR"] = saved_l

    def test_startup_targets_packaged_exe_only(self) -> None:
        from backend.startup import build_startup_command

        cmd = build_startup_command()
        self.assertIn("WinStance.exe", cmd)
        self.assertTrue(cmd.endswith("--minimized"))
        self.assertNotIn("pythonw.exe", cmd.lower())
        self.assertNotIn("main.py", cmd.lower())

    def test_old_main_py_and_legacy_exe_rows_normalized_to_winstance_exe(self) -> None:
        import sqlite3
        import tempfile
        from datetime import date

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "u.db"
            con = sqlite3.connect(str(db_path))
            with con:
                con.execute("CREATE TABLE daily_usage (date TEXT PRIMARY KEY, active_seconds REAL, uptime_seconds REAL)")
                con.execute("CREATE TABLE app_usage (date TEXT, exe_name TEXT, display_name TEXT, seconds REAL, PRIMARY KEY (date, exe_name))")
                today_str = date.today().isoformat()
                con.execute("INSERT INTO app_usage VALUES (?, 'main.py', 'WinStance', 45.0)", (today_str,))
                con.execute("INSERT INTO app_usage VALUES (?, 'LaptopManager.exe', 'Laptop Manager', 15.0)", (today_str,))
            con.close()

            tr = UsageTracker(db_path=db_path, seed_boot_uptime=False)
            try:
                snap = tr.get_usage_snapshot()
                apps = {a["exe"]: a for a in snap["top_apps"]}
                self.assertIn("WinStance.exe", apps)
                self.assertNotIn("main.py", apps)
                self.assertNotIn("LaptopManager.exe", apps)
                self.assertEqual(apps["WinStance.exe"]["seconds"], 60)
                self.assertTrue(snap["weekly_history"][-1]["is_today"])
                self.assertFalse(snap["weekly_history"][0]["is_today"])
            finally:
                tr.stop()

    def test_ui_audit_fixes_present(self) -> None:
        html = Path("ui/index.html").read_text(encoding="utf-8")
        js = Path("ui/app.js").read_text(encoding="utf-8")
        css = Path("ui/styles.css").read_text(encoding="utf-8")
        self.assertIn("v1.0.2", html)
        self.assertEqual(APP_VERSION, "v1.0.2")
        self.assertIn("WinStance", html)
        self.assertNotIn("Stage 6", html)
        self.assertIn("Awake time", html)
        self.assertIn("Awake time", js)
        self.assertIn("Not enough data", js)
        self.assertNotIn("Math.max(4, Math.round((actSec", js)
        self.assertNotIn("Math.max(4, Math.round((upSec", js)
        self.assertIn("min-height:2px", js)
        self.assertNotIn("Empty Permanently", html)
        self.assertNotIn("bin-modal", html)
        self.assertNotIn("empty_recycle_bin", js)
        self.assertIn("cleaner-installer-warn", html)
        self.assertIn("Scan Suggestions", html)
        self.assertIn("btn-detail-explorer", html)
        self.assertIn("storage-total-used-legend", html)
        self.assertIn("storage-total-free-legend", html)
        self.assertNotIn("Free of ${d.total_gb}", js)
        self.assertIn("#tab-cleaner.active", css)
        self.assertIn(".date-cell { white-space: nowrap; }", css)
        self.assertIn('data-theme="light"', css)
        self.assertIn('data-theme="high_contrast"', css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertIn("In progress", html)
        self.assertIn("In progress", js)
        self.assertIn("At least", js)

    def test_at_least_and_in_progress_status_labels_without_complete(self) -> None:
        import sqlite3
        import tempfile
        from datetime import date, timedelta

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "u_status.db"
            today = date(2026, 12, 8)
            d_at_least = (today - timedelta(days=3)).isoformat()  # Dec 5
            d_normal = (today - timedelta(days=1)).isoformat()    # Dec 7
            d_today = today.isoformat()                           # Dec 8

            con = sqlite3.connect(str(db_path))
            with con:
                con.execute("CREATE TABLE daily_usage (date TEXT PRIMARY KEY, active_seconds REAL, uptime_seconds REAL, quality TEXT NOT NULL DEFAULT '')")
                con.execute("CREATE TABLE app_usage (date TEXT, exe_name TEXT, display_name TEXT, seconds REAL, PRIMARY KEY (date, exe_name))")
                con.execute("INSERT INTO daily_usage VALUES (?, 13329.56, 16502.36, 'at_least')", (d_at_least,))
                con.execute("INSERT INTO daily_usage VALUES (?, 12275.66, 14126.45, '')", (d_normal,))
                con.execute("INSERT INTO daily_usage VALUES (?, 300.0, 500.0, '')", (d_today,))
            con.close()

            tr = UsageTracker(db_path=db_path, seed_boot_uptime=False)
            try:
                snap = tr.get_usage_snapshot(today_override=today)
                by_date = {d["date"]: d for d in snap["weekly_history"]}
                self.assertTrue(by_date[d_at_least]["at_least"])
                self.assertEqual(by_date[d_at_least]["status_label"], "At least")
                self.assertFalse(by_date[d_normal]["at_least"])
                self.assertEqual(by_date[d_normal]["status_label"], "")
                self.assertFalse(by_date[d_today]["at_least"])
                self.assertEqual(by_date[d_today]["status_label"], "In progress")
            finally:
                tr.stop()

    def test_nvml_v2_and_disk_idle_pdh_conversion(self) -> None:
        from types import SimpleNamespace
        import backend.telemetry as tel_mod

        fake_nvml = MagicMock()
        fake_nvml.nvmlMemory_v2 = 2
        fake_nvml.NVML_TEMPERATURE_GPU = 0
        fake_nvml.NVML_CLOCK_GRAPHICS = 0
        fake_nvml.nvmlDeviceGetHandleByIndex.return_value = "gpu0"
        fake_nvml.nvmlDeviceGetName.return_value = b"RTX 3050"
        fake_nvml.nvmlDeviceGetUtilizationRates.return_value = SimpleNamespace(gpu=12)
        fake_nvml.nvmlDeviceGetMemoryInfo.return_value = SimpleNamespace(
            used=int(1.1 * (1024 ** 3)), total=4 * (1024 ** 3), reserved=134 * (1024 ** 2)
        )
        fake_nvml.nvmlDeviceGetTemperature.return_value = 48
        fake_nvml.nvmlDeviceGetClockInfo.return_value = 210

        with patch.object(tel_mod, "pynvml", fake_nvml):
            ts = TelemetrySampler(10)
            try:
                gpu = ts._read_gpu()
                self.assertEqual(gpu["vram_used_gb"], 1.1)
                self.assertEqual(gpu["vram_total_gb"], 4.0)
                fake_nvml.nvmlDeviceGetMemoryInfo.assert_called_with("gpu0", version=2)
            finally:
                ts.stop()

        # Verify PDH monitor computes 100 - % Idle Time (mocking pdh values)
        mon = tel_mod._PdhMonitor.__new__(tel_mod._PdhMonitor)
        mon.query = 1
        mon.c_disk_time = 10
        mon.c_disk_read = 11
        mon.c_disk_write = 12
        mon.c_cpu_perf = 13
        mon.disk_available = True
        mon.cpu_perf_available = False
        mon.gpu_engine_available = False
        mon.c_gpu_engine = 0
        mon._enable_gpu_engine = False
        mon._nvidia_luid = None
        mon._last_luid_refresh = 0.0
        mon._primed = True

        # Return 97.5% idle time, 2*MIB read, 1*MIB write
        vals = iter([97.5, 2.0 * tel_mod.MIB, 1.0 * tel_mod.MIB])

        def fake_get_fmt(_c, _t, _r, fmt_ptr):
            obj = fmt_ptr._obj
            obj.CStatus = tel_mod.PDH_CSTATUS_VALID_DATA
            obj.value.doubleValue = next(vals)
            return 0

        with (
            patch.object(tel_mod.pdh, "PdhCollectQueryData", return_value=0),
            patch.object(tel_mod.pdh, "PdhGetFormattedCounterValue", side_effect=fake_get_fmt),
        ):
            disk_res, _, _ = mon.collect()
            self.assertIsNotNone(disk_res)
            assert disk_res is not None
            self.assertAlmostEqual(disk_res[0], 2.5, places=2)
            self.assertAlmostEqual(disk_res[1], 2.0, places=2)
            self.assertAlmostEqual(disk_res[2], 1.0, places=2)

    def test_cpu_percent_uses_get_system_times_deltas(self) -> None:
        import backend.telemetry as tel_mod

        # Win32 GetSystemTimes: kernel already includes idle -> total = d_kernel + d_user = 1000, idle = 850 -> busy = 15%
        self.assertAlmostEqual(
            tel_mod.compute_cpu_percent_from_system_times((1000, 2000, 500), (1850, 2900, 600)),
            15.0,
            places=3,
        )
        self.assertIsNone(tel_mod.compute_cpu_percent_from_system_times((100, 200, 50), (100, 200, 50)))

        samples = iter([(1000, 2000, 500), (1000, 2000, 500), (1750, 2850, 650)])
        with patch.object(tel_mod, "_read_system_times", side_effect=lambda: next(samples)):
            ts = TelemetrySampler(10)
            try:
                pct = ts._read_cpu_percent()
                self.assertAlmostEqual(pct, 25.0, places=3)
            finally:
                ts.stop()

    def test_phase1_compact_layout_min_size_dpi_and_accessibility(self) -> None:
        import ctypes
        import backend.win32_helpers as w32

        self.assertEqual((MIN_WIDTH, MIN_HEIGHT), (480, 480))

        # Verify WM_GETMINMAXINFO enforces MIN_WIDTH x MIN_HEIGHT across 100%, 125%, 150% DPI scaling
        with (
            patch.object(w32.user32, "SetWindowLongPtrW", return_value=999),
            patch.object(w32.user32, "GetWindowLongPtrW", return_value=0),
            patch.object(w32.user32, "SetWindowPos", return_value=1),
            patch.object(w32.user32, "MonitorFromWindow", return_value=0),
        ):
            w32._SUBCLASS_REFS.pop(98765, None)
            w32.enable_frameless_resize(98765, MIN_WIDTH, MIN_HEIGHT)
            cb = w32._SUBCLASS_REFS[98765][0]
            try:
                for scale in (1.0, 1.25, 1.5):
                    mmi = w32.MINMAXINFO()
                    with patch.object(w32, "get_hwnd_scale", return_value=scale):
                        cb(98765, w32.WM_GETMINMAXINFO, 0, ctypes.addressof(mmi))
                    self.assertEqual(mmi.ptMinTrackSize.x, int(round(480 * scale)))
                    self.assertEqual(mmi.ptMinTrackSize.y, int(round(480 * scale)))
            finally:
                w32._SUBCLASS_REFS.pop(98765, None)

        css = Path("ui/styles.css").read_text(encoding="utf-8")
        html = Path("ui/index.html").read_text(encoding="utf-8")
        js = Path("ui/app.js").read_text(encoding="utf-8")

        # Single-row tabs & compact 2x2 overview grid preserved down to MIN_WIDTH
        self.assertIn("flex-wrap: nowrap;", css)
        self.assertNotIn("@media (max-width: 579px) {\n  .overview-kpi-grid", css)
        self.assertIn("min-height: 32px;", css)
        self.assertIn("min-width: 32px;", css)
        self.assertIn("outline: 2px solid var(--accent);", css)
        self.assertIn("--text-muted: #92959C;", css)
        self.assertIn("--text-red-small: #FF6B7F;", css)
        self.assertIn("--accent-text: #FFFFFF;", css)
        self.assertNotIn("display: none;\n}\n\n.toggle-track", css)

        # Modals & controls accessibility
        self.assertIn('role="dialog" aria-modal="true"', html)
        self.assertIn("tab-label-short", html)
        self.assertIn("openModal(", js)
        self.assertIn("closeModal(", js)

    def test_different_machine_fallbacks_no_gpu_no_battery_single_drive_no_controller(self) -> None:
        import ctypes
        import backend.telemetry as tel_mod
        from backend.telemetry import TelemetrySampler
        from backend.usage_tracker import XInputMonitor

        # 1. No hardware GPU detected (pynvml missing AND no DXGI adapter)
        with (
            patch.object(tel_mod, "pynvml", None),
            patch.object(tel_mod, "select_primary_gpu_adapter", return_value=None),
        ):
            ts = TelemetrySampler(10)
            try:
                ts._dxgi_gpu_cache = None
                gpu = ts._read_gpu()
                self.assertFalse(gpu["available"])
                self.assertEqual(gpu["name"], "GPU")
                self.assertEqual(gpu["pct"], 0)
                self.assertEqual(gpu["temp"], "Not available")
            finally:
                ts.stop()

        # 1b. Non-NVIDIA AMD/Intel GPU via DXGI + PDH counters (no NVML needed)
        amd_adapter = {
            "name": "AMD Radeon(TM) Graphics",
            "vendor_id": 0x1002,
            "luid": "luid_0x00000000_0x0000aaaa",
            "vram_total_bytes": 4 * tel_mod.GIB,
        }
        with (
            patch.object(tel_mod, "pynvml", None),
            patch.object(tel_mod, "select_primary_gpu_adapter", return_value=amd_adapter),
        ):
            ts_amd = TelemetrySampler(10)
            try:
                gpu = ts_amd._read_gpu((37, "3D"), 1 * tel_mod.GIB)
                self.assertTrue(gpu["available"])
                self.assertEqual(gpu["name"], "AMD Radeon(TM) Graphics")
                self.assertEqual(gpu["pct"], 37)
                self.assertEqual(gpu["pct_source"], "pdh")
                self.assertEqual(gpu["vram_used_gb"], 1.0)
                self.assertEqual(gpu["vram_total_gb"], 4.0)
                self.assertEqual(gpu["temp"], "Not available")
            finally:
                ts_amd.stop()

        ts = TelemetrySampler(10)
        try:
            # 2. No battery (psutil returns None, Windows BatteryFlag = 255 / 128)
            for flag in (128, 255):
                def _fake_power_status(ptr, flag_val=flag):
                    ctypes.cast(ptr, ctypes.POINTER(tel_mod.SYSTEM_POWER_STATUS)).contents.BatteryFlag = flag_val
                    return 1

                with (
                    patch.object(tel_mod.psutil, "sensors_battery", return_value=None),
                    patch.object(tel_mod.kernel32, "GetSystemPowerStatus", side_effect=_fake_power_status),
                ):
                    bat = ts._read_battery_status()
                    self.assertIsNone(bat["pct"])
                    self.assertEqual(bat["state"], "No battery detected")

            # 3. Single drive only (C:\)
            part = type("Part", (), {"device": "C:\\", "mountpoint": "C:\\", "opts": "rw,fixed", "fstype": "NTFS"})()
            usage = type("Usage", (), {"total": 256 * 1024**3, "used": 100 * 1024**3, "free": 156 * 1024**3, "percent": 39.1})()
            with (
                patch.object(tel_mod.psutil, "disk_partitions", return_value=[part]),
                patch.object(tel_mod.psutil, "disk_usage", return_value=usage),
            ):
                drives = ts._read_storage_drives()
            self.assertEqual(len(drives), 1)
            self.assertEqual(drives[0]["letter"], "C:")
        finally:
            ts.stop()

        # 4. No XInput controller attached (all slots return None)
        poller = XInputMonitor(read_slot_fn=lambda _idx: None)
        self.assertFalse(poller.poll(now_mono=10.0))
        self.assertEqual(poller.connected_count, 0)
        self.assertIsNone(poller.last_activity_mono)

    def test_webview2_runtime_check_and_polish_and_no_personal_paths(self) -> None:
        import subprocess
        import winreg
        import backend.win32_helpers as w32

        with patch.object(w32.winreg, "OpenKey", side_effect=OSError("missing")):
            self.assertFalse(w32.has_webview2_runtime())

        class _FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with (
            patch.object(w32.winreg, "OpenKey", return_value=_FakeKey()),
            patch.object(w32.winreg, "QueryValueEx", return_value=("131.0.2903.86", winreg.REG_SZ)),
        ):
            self.assertTrue(w32.has_webview2_runtime())

        main_src = Path("main.py").read_text(encoding="utf-8")
        self.assertIn("has_webview2_runtime()", main_src)
        self.assertIn("show_fatal_error(", main_src)
        self.assertIn("if not self._frameless_hooked:", main_src)
        self.assertIn("self.guard.release()", main_src)

        import tempfile
        from backend.usage_tracker import UsageTracker
        with tempfile.TemporaryDirectory() as td_ut:
            ut = UsageTracker(db_path=Path(td_ut) / "u.db", enable_file_log=False)
            ut.stop()
            ut.stop()  # Must be idempotent without closed-DB ProgrammingError

        js = Path("ui/app.js").read_text(encoding="utf-8")
        css = Path("ui/styles.css").read_text(encoding="utf-8")
        self.assertIn('ovGpuTitleEl.textContent = "GPU";', js)
        self.assertIn("No hardware GPU detected", js)
        self.assertIn("Hardware GPU telemetry not available", js)
        self.assertIn(".value-na", css)

        tracked = subprocess.check_output(["git", "ls-files"], text=True).splitlines()
        forbidden = (
            "C:\\\\" + "Users\\\\" + "Asus",
            "C:\\" + "Users\\" + "Asus",
            "ASUS" + " TUF",
            "Asus" + "Tuf",
            "aryan" + "jadhav",
        )
        hits = []
        for rel in tracked:
            p = Path(rel)
            if p.suffix.lower() in {".ico", ".png"} or not p.is_file():
                continue
            txt = p.read_text(encoding="utf-8", errors="ignore")
            for marker in forbidden:
                if marker.lower() in txt.lower():
                    hits.append(f"{rel}: {marker}")
        self.assertEqual(hits, [])

    def test_idle_cpu_ui_only_pause_and_visible_tab_rendering(self) -> None:
        import time
        import main as main_mod
        from backend.telemetry import TelemetrySampler

        css = Path("ui/styles.css").read_text(encoding="utf-8")
        js = Path("ui/app.js").read_text(encoding="utf-8")
        main_src = Path("main.py").read_text(encoding="utf-8")

        # 1. Ring arc SVG drop-shadow filter and continuous transition removed
        ring_block = css.split(".ring-arc {", 1)[1].split("}", 1)[0]
        self.assertNotIn("drop-shadow", ring_block)
        self.assertNotIn("transition:", ring_block)

        # 2. Only the visible tab is rendered on init/refresh; UI polling stops completely when paused
        self.assertIn("function renderVisibleTab(", js)
        self.assertIn("window.setUiPaused = function setUiPaused(", js)
        self.assertIn("stopPollTimer();", js)
        self.assertIn("startPollTimer();", js)
        self.assertIn("renderVisibleTab(state);", js)
        self.assertNotIn("renderOverview(state);\n    renderPerformance(state);", js)

        # 3. Runtime pauses UI on minimize/hide and resumes on restore/show without touching telemetry/tracker
        self.assertIn("window.events.minimized += runtime.on_minimized", main_src)
        self.assertIn("window.events.restored += runtime.on_restored", main_src)

        eval_calls: list[str] = []

        class _FakeWin:
            uid = "fake"
            def hide(self): pass
            def show(self): pass
            def restore(self): pass
            def minimize(self): pass
            def evaluate_js(self, code: str):
                eval_calls.append(code)

        class _FakeGuard:
            def release(self): pass

        class _FakeTracker:
            def stop(self): pass

        ts = TelemetrySampler(10)
        try:
            snap_before = ts.get_snapshot()
            rt = main_mod.AppRuntime(
                start_minimized=False,
                guard=_FakeGuard(),
                telemetry=ts,
                usage_tracker=_FakeTracker(),
            )
            rt.window = _FakeWin()
            rt.on_minimized()
            self.assertTrue(rt._ui_paused)
            rt.on_restored()
            self.assertFalse(rt._ui_paused)
            rt.hide_to_tray()
            self.assertTrue(rt._ui_paused)
            with patch.object(main_mod, "apply_windows11_style"), patch.object(main_mod, "focus_hwnd"):
                rt._frameless_hooked = True
                rt.show_window()
            self.assertFalse(rt._ui_paused)

            time.sleep(0.2)
            self.assertTrue(any("setUiPaused(true)" in c for c in eval_calls))
            self.assertTrue(any("setUiPaused(false)" in c for c in eval_calls))
            snap_after = ts.get_snapshot()
            self.assertEqual(snap_before["device"], snap_after["device"])
            self.assertIn("cpu_pct", snap_after["overview"])
        finally:
            ts.stop()

    def test_gpu_luid_mapping_engine_clamp_reset_and_nvml_fallback(self) -> None:
        import backend.telemetry as tel_mod

        target_luid = "luid_0x00000000_0x0000fa69"
        other_luid = "luid_0x00000000_0x0001232e"

        # 1. DXGI adapter lookup picks NVIDIA vendor LUID and skips non-NVIDIA/software adapters
        with patch.object(
            tel_mod,
            "enumerate_dxgi_gpus",
            return_value=[
                {"name": "AMD Radeon Graphics", "vendor_id": 0x1002, "luid": other_luid, "vram_total_bytes": 512},
                {"name": "NVIDIA GeForce RTX", "vendor_id": 0x10DE, "luid": target_luid, "vram_total_bytes": 4096},
            ],
        ):
            self.assertEqual(tel_mod.get_nvidia_adapter_luid(), target_luid)
        with patch.object(tel_mod, "enumerate_dxgi_gpus", return_value=[]):
            self.assertIsNone(tel_mod.get_nvidia_adapter_luid())
        real_luid = tel_mod.get_nvidia_adapter_luid()
        if real_luid is not None:
            self.assertTrue(real_luid.startswith("luid_0x"))

        # 2. Aggregates ONLY matching LUID across 5 engine buckets, takes highest engine, clamps 0..100
        samples = [
            (f"pid_100_{other_luid}_phys_0_eng_0_engtype_3d", 95.0),
            (f"pid_101_{target_luid}_phys_0_eng_0_engtype_3d", 12.4),
            (f"pid_102_{target_luid}_phys_0_eng_0_engtype_3d", 18.2),
            (f"pid_103_{target_luid}_phys_0_eng_1_engtype_copy", 44.0),
            (f"pid_104_{target_luid}_phys_0_eng_2_engtype_videodecode", 21.0),
            (f"pid_105_{target_luid}_phys_0_eng_3_engtype_videoencode", 5.0),
            (f"pid_106_{target_luid}_phys_0_eng_4_engtype_compute_0", 30.0),
            (f"pid_107_{target_luid}_phys_0_eng_5_engtype_cuda", 10.0),
        ]
        res = tel_mod.aggregate_gpu_engine_utilization(samples, target_luid)
        self.assertEqual(res, (44, "Copy"))

        # Clamps >100% transient spikes to 100 and <0 to 0
        spike_samples = [
            (f"pid_1_{target_luid}_phys_0_eng_0_engtype_3d", 72.5),
            (f"pid_2_{target_luid}_phys_0_eng_0_engtype_3d", 42.1),
        ]
        self.assertEqual(tel_mod.aggregate_gpu_engine_utilization(spike_samples, target_luid), (100, "3D"))
        self.assertEqual(
            tel_mod.aggregate_gpu_engine_utilization(
                [(f"pid_1_{target_luid}_phys_0_eng_0_engtype_3d", -4.0)], target_luid
            ),
            (0, "3D"),
        )
        # Missing LUID returns None cleanly -> triggers NVML fallback
        self.assertIsNone(tel_mod.aggregate_gpu_engine_utilization(samples, "luid_0x00000000_0xdeadbeef"))

        # 3. LUID change after driver reset / sleep recovers automatically
        mon = tel_mod._PdhMonitor.__new__(tel_mod._PdhMonitor)
        mon.query = 1
        mon.c_disk_time = 0
        mon.c_disk_read = 0
        mon.c_disk_write = 0
        mon.c_cpu_perf = 0
        mon.c_gpu_engine = 2
        mon.disk_available = False
        mon.cpu_perf_available = False
        mon.gpu_engine_available = True
        mon._enable_gpu_engine = True
        mon._nvidia_luid = "luid_0x00000000_0x00001111"
        mon._gpu_luid = "luid_0x00000000_0x00001111"
        mon._prefer_nvidia_only = True
        mon.gpu_mem_available = False
        mon._last_luid_refresh = 1000.0
        mon._primed = True

        new_luid = "luid_0x00000000_0x00002222"
        with (
            patch.object(tel_mod.pdh, "PdhCollectQueryData", return_value=0),
            patch.object(mon, "_read_gpu_engine_array", return_value=[(f"pid_5_{new_luid}_phys_0_eng_0_engtype_3d", 37.6)]),
            patch.object(tel_mod, "get_nvidia_adapter_luid", return_value=new_luid),
            patch.object(tel_mod.time, "monotonic", return_value=1001.0),
        ):
            _, _, gpu_pdh = mon.collect()
        self.assertEqual(gpu_pdh, (38, "3D"))
        self.assertEqual(mon._nvidia_luid, new_luid)

        # 4. NVML fallback preserves VRAM and temperature and swaps tooltip cleanly
        ts = TelemetrySampler(10)
        try:
            fake_nvml = MagicMock()
            fake_nvml.NVML_TEMPERATURE_GPU = 0
            fake_nvml.NVML_CLOCK_GRAPHICS = 0
            fake_nvml.nvmlDeviceGetUtilizationRates.return_value = type("U", (), {"gpu": 19})()
            fake_nvml.nvmlDeviceGetMemoryInfo.return_value = type("M", (), {"used": 2 * tel_mod.GIB, "total": 4 * tel_mod.GIB})()
            fake_nvml.nvmlDeviceGetTemperature.return_value = 51
            fake_nvml.nvmlDeviceGetClockInfo.return_value = 600
            ts._nvml_ready = True
            ts._gpu_handle = object()
            ts._gpu_name = "Test RTX"

            with patch.object(tel_mod, "pynvml", fake_nvml):
                pdh_res = ts._read_gpu((42, "3D"))
                self.assertEqual(pdh_res["pct"], 42)
                self.assertEqual(pdh_res["pct_source"], "pdh")
                self.assertEqual(pdh_res["pct_tooltip"], "Busiest GPU engine, like Task Manager")
                self.assertEqual(pdh_res["vram_used_gb"], 2.0)
                self.assertEqual(pdh_res["temp"], "51 °C")

                fb_res = ts._read_gpu(None)
                self.assertEqual(fb_res["pct"], 19)
                self.assertEqual(fb_res["pct_source"], "nvml")
                self.assertIn("NVML fallback", fb_res["pct_tooltip"])
                self.assertEqual(fb_res["vram_used_gb"], 2.0)
                self.assertEqual(fb_res["temp"], "51 °C")
        finally:
            ts.stop()

        js = Path("ui/app.js").read_text(encoding="utf-8")
        self.assertIn("Busiest GPU engine, like Task Manager", js)
        self.assertIn("ovGpuValEl.title = gpuTooltip;", js)
        self.assertIn("perfGpuValEl.title =", js)

    def test_network_throughput_and_universal_vram_extraction(self) -> None:
        import backend.telemetry as tel_mod

        mem_samples = [
            ("luid_0x00000000_0x00001111_phys_0", float(512 * tel_mod.MIB)),
            ("luid_0x00000000_0x00002222_phys_0", float(2 * tel_mod.GIB)),
        ]
        self.assertEqual(
            tel_mod.extract_gpu_dedicated_usage_bytes(mem_samples, "luid_0x00000000_0x00002222"),
            2 * tel_mod.GIB,
        )
        self.assertIsNone(
            tel_mod.extract_gpu_dedicated_usage_bytes(mem_samples, "luid_0x00000000_0xdeadbeef")
        )

        best = tel_mod.select_primary_gpu_adapter(
            [
                {"name": "Intel(R) UHD", "vendor_id": 0x8086, "luid": "luid_igpu", "vram_total_bytes": 128},
                {"name": "AMD Radeon RX", "vendor_id": 0x1002, "luid": "luid_dgpu", "vram_total_bytes": 8 * tel_mod.GIB},
            ]
        )
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best["name"], "AMD Radeon RX")

        ts = TelemetrySampler(10)
        try:
            net0 = type("Net", (), {"bytes_recv": 1_000_000, "bytes_sent": 500_000})()
            net1 = type("Net", (), {"bytes_recv": 2_250_000, "bytes_sent": 750_000})()
            ts._prev_net_io = net0
            ts._prev_net_ts = 100.0
            ts._last_net_nic_ts = 100.0
            ts._net_adapter_cache = "Wi-Fi"
            with (
                patch.object(ts, "_safe_psutil_net_pernic", return_value=None),
                patch.object(ts, "_safe_psutil_net_io", return_value=net1),
                patch.object(tel_mod.time, "monotonic", return_value=101.0),
            ):
                down_mbps, up_mbps, adapter = ts._read_network_activity()
            self.assertEqual(adapter, "Wi-Fi")
            self.assertAlmostEqual(down_mbps, 10.0, places=1)
            self.assertAlmostEqual(up_mbps, 2.0, places=1)
        finally:
            ts.stop()

    def test_network_activity_matches_displayed_adapter_and_multi_nic(self) -> None:
        import backend.telemetry as tel_mod

        ts = TelemetrySampler(10)
        try:
            st = {
                "Wi-Fi": type("St", (), {"isup": True})(),
                "Ethernet": type("St", (), {"isup": True})(),
                "vEthernet (Default)": type("St", (), {"isup": True})(),
            }
            p0 = {
                "Wi-Fi": type("Net", (), {"bytes_recv": 1_000_000, "bytes_sent": 200_000})(),
                "Ethernet": type("Net", (), {"bytes_recv": 9_000_000, "bytes_sent": 9_000_000})(),
                "vEthernet (Default)": type("Net", (), {"bytes_recv": 0, "bytes_sent": 0})(),
            }
            # Only Wi-Fi and vEthernet transfer; Ethernet (with higher total bytes) is idle ->
            # rate & name must reflect Wi-Fi alone and exclude vEthernet!
            p1 = {
                "Wi-Fi": type("Net", (), {"bytes_recv": 2_250_000, "bytes_sent": 450_000})(),
                "Ethernet": type("Net", (), {"bytes_recv": 9_000_000, "bytes_sent": 9_000_000})(),
                "vEthernet (Default)": type("Net", (), {"bytes_recv": 5_000_000, "bytes_sent": 0})(),
            }
            ts._prev_net_pernic = p0
            ts._prev_net_ts = 100.0
            ts._net_stats_cache = st
            ts._last_net_nic_ts = 100.0
            with (
                patch.object(ts, "_safe_psutil_net_pernic", return_value=p1),
                patch.object(ts, "_safe_psutil_net_if_stats", return_value=st),
                patch.object(tel_mod.time, "monotonic", return_value=101.0),
            ):
                down1, up1, adp1 = ts._read_network_activity()
            self.assertEqual(adp1, "Wi-Fi")
            self.assertAlmostEqual(down1, 10.0, places=1)
            self.assertAlmostEqual(up1, 2.0, places=1)

            # Next tick: BOTH Wi-Fi and Ethernet transfer -> total matches both and label says All active (2)
            p2 = {
                "Wi-Fi": type("Net", (), {"bytes_recv": 3_500_000, "bytes_sent": 450_000})(),
                "Ethernet": type("Net", (), {"bytes_recv": 10_250_000, "bytes_sent": 9_250_000})(),
                "vEthernet (Default)": type("Net", (), {"bytes_recv": 5_000_000, "bytes_sent": 0})(),
            }
            with (
                patch.object(ts, "_safe_psutil_net_pernic", return_value=p2),
                patch.object(ts, "_safe_psutil_net_if_stats", return_value=st),
                patch.object(tel_mod.time, "monotonic", return_value=102.0),
            ):
                down2, up2, adp2 = ts._read_network_activity()
            self.assertEqual(adp2, "All active (2)")
            self.assertAlmostEqual(down2, 20.0, places=1)
            self.assertAlmostEqual(up2, 2.0, places=1)
        finally:
            ts.stop()

    def test_battery_plugged_in_states_charging_full_and_held_limit(self) -> None:
        import backend.telemetry as tel_mod
        from types import SimpleNamespace

        def _fake_sps(ac: int, flag: int, pct: int):
            def _fill(ptr):
                obj = ptr._obj
                obj.ACLineStatus = ac
                obj.BatteryFlag = flag
                obj.BatteryLifePercent = pct
                obj.BatteryLifeTime = 0xFFFFFFFF
                return 1

            return _fill

        with (
            patch("backend.telemetry.psutil.sensors_battery", return_value=SimpleNamespace(percent=80, power_plugged=True, secsleft=-2)),
            patch("backend.telemetry.kernel32.GetSystemPowerStatus", side_effect=_fake_sps(1, 1, 80)),
        ):
            self.assertEqual(TelemetrySampler._read_battery_status(), {"pct": 80, "state": "Plugged in"})

        with (
            patch("backend.telemetry.psutil.sensors_battery", return_value=SimpleNamespace(percent=62, power_plugged=True, secsleft=-2)),
            patch("backend.telemetry.kernel32.GetSystemPowerStatus", side_effect=_fake_sps(1, 9, 62)),
        ):
            self.assertEqual(TelemetrySampler._read_battery_status(), {"pct": 62, "state": "Plugged in · Charging"})

        with (
            patch("backend.telemetry.psutil.sensors_battery", return_value=SimpleNamespace(percent=100, power_plugged=True, secsleft=-2)),
            patch("backend.telemetry.kernel32.GetSystemPowerStatus", side_effect=_fake_sps(1, 1, 100)),
        ):
            self.assertEqual(TelemetrySampler._read_battery_status(), {"pct": 100, "state": "Plugged in · Full"})

    def test_save_settings_is_thread_safe_no_lost_updates_or_tmp_race(self) -> None:
        import json
        import os
        import tempfile
        import threading
        import time
        import backend.config as cfg

        orig_dumps = json.dumps
        active = {"count": 0, "max": 0}
        probe_lock = threading.Lock()

        def slow_dumps(*args, **kwargs):
            with probe_lock:
                active["count"] += 1
                active["max"] = max(active["max"], active["count"])
            try:
                time.sleep(0.02)
                return orig_dumps(*args, **kwargs)
            finally:
                with probe_lock:
                    active["count"] -= 1

        with tempfile.TemporaryDirectory() as td:
            errors: list[BaseException] = []
            updates_list = [
                {"theme": "light"},
                {"idle_threshold_min": 10},
                {"advisor_large_file_mb": 100},
                {"start_with_windows": True},
            ]

            def worker(upd: dict) -> None:
                try:
                    cfg.save_settings(upd)
                except BaseException as exc:
                    errors.append(exc)

            with (
                patch.dict(os.environ, {"WINSTANCE_DATA_DIR": td}),
                patch.object(cfg.json, "dumps", side_effect=slow_dumps),
            ):
                threads = [threading.Thread(target=worker, args=(u,)) for u in updates_list]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)
                final = cfg.load_settings()

            self.assertEqual(errors, [])
            self.assertEqual(active["max"], 1)
            self.assertEqual(final["theme"], "light")
            self.assertEqual(final["idle_threshold_min"], 10)
            self.assertEqual(final["advisor_large_file_mb"], 100)
            self.assertTrue(final["start_with_windows"])

    def test_load_settings_bad_bytes_and_per_key_wrong_types_fallback(self) -> None:
        import json
        import os
        import tempfile
        import backend.config as cfg

        defaults = cfg.default_settings()
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"WINSTANCE_DATA_DIR": td}):
                settings_file = Path(td) / "settings.json"

                # 1. Corrupt non-UTF-8 bytes must fall back cleanly to defaults
                settings_file.write_bytes(b"\xff\xfe\x80\x81not-utf8-or-json")
                self.assertEqual(cfg.load_settings(), defaults)

                # 2. Valid JSON but non-dict top-level (e.g. list) must return defaults
                settings_file.write_text("[1, 2, 3]", encoding="utf-8")
                self.assertEqual(cfg.load_settings(), defaults)

                # 3. Mix of valid and wrong-type / invalid values: keep valid, reset only invalid
                mixed = {
                    "window_x": "bad",
                    "window_y": True,
                    "window_width": 900,
                    "window_height": "oops",
                    "start_with_windows": "yes",
                    "theme": "light",
                    "idle_threshold_min": True,
                    "advisor_large_file_mb": 999,
                    "ignored_advisor_ids": [123, "keep_id"],
                    "ignored_advisor_labels": ["not_a_dict"],
                    "advisor_custom_folders": 42,
                }
                settings_file.write_text(json.dumps(mixed), encoding="utf-8")
                loaded = cfg.load_settings()

                self.assertIsNone(loaded["window_x"])
                self.assertIsNone(loaded["window_y"])
                self.assertEqual(loaded["window_width"], 900)
                self.assertEqual(loaded["window_height"], defaults["window_height"])
                self.assertEqual(loaded["start_with_windows"], False)
                self.assertEqual(loaded["theme"], "light")
                self.assertEqual(loaded["idle_threshold_min"], defaults["idle_threshold_min"])
                self.assertEqual(loaded["advisor_large_file_mb"], defaults["advisor_large_file_mb"])
                self.assertEqual(loaded["ignored_advisor_ids"], ["keep_id"])
                self.assertEqual(loaded["ignored_advisor_labels"], {})
                self.assertEqual(loaded["advisor_custom_folders"], [])

                # Invalid theme string also resets to default
                settings_file.write_text(json.dumps({"theme": "neon", "window_width": -10}), encoding="utf-8")
                loaded2 = cfg.load_settings()
                self.assertEqual(loaded2["theme"], defaults["theme"])
                self.assertEqual(loaded2["window_width"], defaults["window_width"])

    def test_dxgi_gpu_without_pdh_counters_reports_none_not_zero(self) -> None:
        import backend.telemetry as tel_mod

        ts = TelemetrySampler(10)
        try:
            ts._nvml_ready = False
            ts._gpu_handle = None
            ts._dxgi_gpu_cache = {
                "name": "Intel(R) UHD Graphics",
                "vendor_id": 0x8086,
                "luid": "luid_0x00000000_0x00001234",
                "vram_total_bytes": 4 * tel_mod.GIB,
            }
            ts._last_dxgi_ts = tel_mod.time.monotonic()
            with patch.object(ts, "_init_nvml", return_value=None):
                gpu = ts._read_gpu(None, None)
            self.assertTrue(gpu["available"])
            self.assertIsNone(gpu["pct"])
            self.assertEqual(gpu["pct_source"], "dxgi")
            self.assertIsNone(gpu["vram_used_gb"])
            self.assertEqual(gpu["vram_total_gb"], 4.0)
        finally:
            ts.stop()

        js = Path("ui/app.js").read_text(encoding="utf-8")
        self.assertIn("gpuPctAvailable", js)
        self.assertIn("ov.gpu_pct !== null", js)
        self.assertIn('ov.gpu_vram_gb !== null', js)

    def test_telemetry_pause_stops_sampling_and_resets_baselines_on_resume(self) -> None:
        ts = TelemetrySampler(10)
        try:
            sample_calls: list[float] = []
            with patch.object(ts, "_sample_once", side_effect=lambda: sample_calls.append(1.0)):
                ts.set_paused(True)
                ts.start()
                # Even if _stop_event.wait(1.0) were reached, paused blocks immediately on _resume_event
                import time
                time.sleep(0.15)
                self.assertEqual(sample_calls, [])

                with patch.object(ts, "_reset_delta_baselines", wraps=ts._reset_delta_baselines) as reset_spy:
                    ts.set_paused(False)
                    reset_spy.assert_called_once()
        finally:
            ts.stop()

    def test_telemetry_stop_joins_threads_before_closing_hardware_handles(self) -> None:
        import threading
        import backend.telemetry as tel_mod

        ts = TelemetrySampler(10)
        events: list[str] = []
        worker_done = threading.Event()
        slow_done = threading.Event()

        def fake_fast() -> None:
            while not ts._stop_event.is_set():
                ts._stop_event.wait(0.02)
            events.append("fast_thread_exited")
            worker_done.set()

        def fake_slow() -> None:
            while not ts._stop_event.is_set():
                ts._stop_event.wait(0.02)
            events.append("slow_thread_exited")
            slow_done.set()

        fake_nvml = MagicMock()
        fake_nvml.nvmlShutdown.side_effect = lambda: events.append("nvml_shutdown")
        ts._nvml_ready = True

        t_fast = threading.Thread(target=fake_fast, daemon=True)
        t_slow = threading.Thread(target=fake_slow, daemon=True)
        ts._thread = t_fast
        ts._slow_thread = t_slow
        t_fast.start()
        t_slow.start()

        with (
            patch.object(ts._pdh, "close", side_effect=lambda: events.append("pdh_close")),
            patch.object(tel_mod, "pynvml", fake_nvml),
        ):
            ts.stop()

        self.assertTrue(worker_done.is_set())
        self.assertTrue(slow_done.is_set())
        self.assertIn("pdh_close", events)
        self.assertIn("nvml_shutdown", events)
        self.assertLess(events.index("fast_thread_exited"), events.index("pdh_close"))
        self.assertLess(events.index("slow_thread_exited"), events.index("pdh_close"))
        self.assertLess(events.index("fast_thread_exited"), events.index("nvml_shutdown"))

    def test_telemetry_errors_are_logged(self) -> None:
        ts = TelemetrySampler(10)
        try:
            with self.assertLogs(ts._logger, level="WARNING") as cm:
                ts._error_last_logged.clear()
                ts._log_error("run_loop", "Telemetry sampling step failed", RuntimeError("boom"))
            self.assertTrue(any("Telemetry sampling step failed: RuntimeError: boom" in m for m in cm.output))
        finally:
            ts.stop()

    def test_toggle_maximize_restore_preserves_zero_coordinates(self) -> None:
        import main as app_main

        rt = app_main.AppRuntime.__new__(app_main.AppRuntime)
        rt.window = object()
        rt._hwnd = 12345
        rt.is_maximized = True
        rt._restore_bounds = None
        rt._programmatic_move_until = 0.0

        set_calls: list[tuple[int, int, int, int, int]] = []
        with (
            patch.object(app_main, "cancel_native_drag"),
            patch.object(rt, "_ensure_hwnd", return_value=12345),
            patch.object(app_main, "load_settings", return_value={"window_x": 0, "window_y": 0, "window_width": 980, "window_height": 700}),
            patch.object(app_main, "clamp_window_position", side_effect=lambda x, y, w, h: (x, y)),
            patch.object(app_main, "get_hwnd_scale", return_value=1.0),
            patch.object(app_main, "set_window_bounds_physical", side_effect=lambda *args: set_calls.append(args)),
            patch.object(rt, "persist_window_bounds"),
        ):
            res = rt.toggle_maximize()

        self.assertFalse(res)
        self.assertEqual(set_calls, [(12345, 0, 0, 980, 700)])

    def test_ui_actions_show_error_toast_on_failures(self) -> None:
        import shutil
        import subprocess

        js = Path("ui/app.js").read_text(encoding="utf-8")
        css = Path("ui/styles.css").read_text(encoding="utf-8")
        self.assertIn(".toast.toast-error", css)
        self.assertIn("function showErrorToast(", js)
        self.assertIn('showErrorToast("Storage Advisor scan failed.", err)', js)
        self.assertIn('showErrorToast("Could not export usage CSV.", err)', js)
        self.assertIn('showErrorToast("Could not load weekly usage history.", err)', js)
        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run([node_bin, "--check", "ui/app.js"], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_installer_spec_and_readme_release_safety_checks(self) -> None:
        iss = Path("installer/WinStance.iss").read_text(encoding="utf-8")
        self.assertIn("OutputBaseFilename=WinStance-Setup", iss)
        self.assertNotIn("OutputBaseFilename=WinStance-Setup-v", iss)
        self.assertIn("SuppressibleMsgBox(", iss)
        self.assertIn(r"AppMutex=Local\WinStanceMutex", iss)
        self.assertIn(r"RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'WinStance')", iss)
        self.assertIn(r"RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'Laptop Manager')", iss)

        spec = Path("WinStance.spec").read_text(encoding="utf-8")
        self.assertNotIn("upx=True", spec)
        self.assertGreaterEqual(spec.count("upx=False"), 2)
        self.assertIn("WinStance.exe.config", spec)

        import xml.etree.ElementTree as ET

        exe_cfg = Path("WinStance.exe.config")
        self.assertTrue(exe_cfg.exists())
        root = ET.fromstring(exe_cfg.read_text(encoding="utf-8"))
        remote_el = root.find("./runtime/loadFromRemoteSources")
        self.assertIsNotNone(remote_el)
        assert remote_el is not None
        self.assertEqual(remote_el.attrib.get("enabled"), "true")

        readme = Path("README.md").read_text(encoding="utf-8")
        self.assertIn("https://github.com/Aryan14-art/WinStance/releases/latest/download/WinStance-Setup.exe", readme)
        self.assertIn("SmartScreen", readme)
        self.assertNotIn("disable SmartScreen", readme.lower())
        self.assertIn("Portable (GitHub Releases)", readme)

        release_doc = Path("RELEASE.md").read_text(encoding="utf-8")
        self.assertIn("WinStance-Setup.exe", release_doc)
        self.assertNotIn("WinStance-Setup-v1.0.2.exe", release_doc)


if __name__ == "__main__":
    unittest.main()
