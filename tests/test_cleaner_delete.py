"""Tests for Storage Advisor actions, filtering, sorting, dismissal, registry reading, and Explorer navigation."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import winreg

from backend.api import LaptopManagerAPI
from backend.cleaner import (
    SandboxCleanerBackend,
    open_path_in_explorer,
    open_windows_settings,
    query_advisor_items,
    scan_installed_programs,
)
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class StorageAdvisorBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.sample_dir = self.root / "MyDownloads"
        self.sample_dir.mkdir(parents=True, exist_ok=True)
        self.sample_file = self.sample_dir / "installer_v1.msi"
        self.sample_file.write_bytes(b"X" * 1024)
        self.log_path = self.root / "advisor.log"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_no_destructive_deletion_apis_exposed(self) -> None:
        for removed_name in (
            "delete_selected",
            "start_delete_selected",
            "get_delete_progress",
            "cancel_delete_job",
            "empty_recycle_bin",
        ):
            self.assertFalse(hasattr(LaptopManagerAPI, removed_name), f"{removed_name} should be removed")

    def test_open_in_explorer_validates_paths_and_uses_safe_args(self) -> None:
        for bad in (
            "",
            "relative\\file.txt",
            str(self.sample_dir / ".." / "MyDownloads" / "installer_v1.msi"),
            "-flag",
            "/flag",
            "C:\\does_not_exist_12345.bin",
            f"{self.sample_file}\x00evil",
        ):
            res = open_path_in_explorer(bad, sandbox_mode=False, log_path=self.log_path)
            self.assertFalse(res["ok"], f"Expected invalid path rejection for: {bad!r}")

        sim_file = open_path_in_explorer(str(self.sample_file), sandbox_mode=True, log_path=self.log_path)
        self.assertTrue(sim_file["ok"])
        self.assertTrue(sim_file["sandbox_simulated"])
        self.assertEqual(sim_file["mode"], "select")
        self.assertEqual(sim_file["command"], ["explorer.exe", f"/select,{os.path.normpath(str(self.sample_file))}"])

        with patch("backend.cleaner.subprocess.Popen") as popen_mock:
            real_file = open_path_in_explorer(str(self.sample_file), sandbox_mode=False, log_path=self.log_path)
            self.assertTrue(real_file["ok"])
            self.assertEqual(real_file["mode"], "select")
            popen_mock.assert_called_once_with(["explorer.exe", f"/select,{os.path.normpath(str(self.sample_file))}"])

            popen_mock.reset_mock()
            real_dir = open_path_in_explorer(str(self.sample_dir), sandbox_mode=False, log_path=self.log_path)
            self.assertTrue(real_dir["ok"])
            self.assertEqual(real_dir["mode"], "folder")
            popen_mock.assert_called_once_with(["explorer.exe", os.path.normpath(str(self.sample_dir))])

    def test_open_windows_settings_allowlist_only(self) -> None:
        bad = open_windows_settings("arbitrary_cmd", sandbox_mode=True, log_path=self.log_path)
        self.assertFalse(bad["ok"])

        for key in ("apps", "storage", "recycle_bin"):
            sim = open_windows_settings(key, sandbox_mode=True, log_path=self.log_path)
            self.assertTrue(sim["ok"])
            self.assertTrue(sim["sandbox_simulated"])

        with (
            patch("backend.cleaner.subprocess.Popen") as popen_mock,
            patch("backend.cleaner.os.startfile") as startfile_mock,
        ):
            self.assertTrue(open_windows_settings("apps", sandbox_mode=False, log_path=self.log_path)["ok"])
            startfile_mock.assert_called_once_with("ms-settings:appsfeatures")
            self.assertTrue(open_windows_settings("recycle_bin", sandbox_mode=False, log_path=self.log_path)["ok"])
            popen_mock.assert_called_once_with(["explorer.exe", "shell:RecycleBinFolder"])

    def test_installed_programs_registry_reader(self) -> None:
        class _FakeKey:
            def __init__(self, path: str) -> None:
                self.path = path

            def __enter__(self) -> _FakeKey:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        subkeys_data = {
            "AppA": {
                "DisplayName": "Large Tool Pro",
                "Publisher": "Example Corp",
                "DisplayVersion": "3.1",
                "EstimatedSize": 500_000,  # KB -> ~512 MB
                "InstallDate": "20250601",
                "InstallLocation": str(self.sample_dir),
                "SystemComponent": 0,
            },
            "SysComp": {
                "DisplayName": "Hidden System Driver",
                "EstimatedSize": 999_999,
                "SystemComponent": 1,
            },
        }

        def fake_open_key(hive: object, subkey: str) -> _FakeKey:
            if subkey.endswith(r"\Uninstall"):
                tag = "HKCU" if hive == winreg.HKEY_CURRENT_USER else "HKLM"
                return _FakeKey(f"{tag}:{subkey}")
            for name in subkeys_data:
                if subkey.endswith(name):
                    return _FakeKey(name)
            raise OSError("missing")

        def fake_query_info(key: _FakeKey) -> tuple[int, int, int]:
            if key.path.startswith("HKCU:"):
                return (len(subkeys_data), 0, 0)
            return (0, 0, 0)

        def fake_enum_key(key: _FakeKey, idx: int) -> str:
            return list(subkeys_data.keys())[idx]

        def fake_query_val(key: _FakeKey, name: str) -> tuple[object, int]:
            vals = subkeys_data.get(key.path, {})
            if name not in vals:
                raise OSError("not set")
            return vals[name], 1

        with (
            patch("backend.cleaner.winreg.OpenKey", side_effect=fake_open_key),
            patch("backend.cleaner.winreg.QueryInfoKey", side_effect=fake_query_info),
            patch("backend.cleaner.winreg.EnumKey", side_effect=fake_enum_key),
            patch("backend.cleaner.winreg.QueryValueEx", side_effect=fake_query_val),
        ):
            programs = scan_installed_programs(now_ts=time.time())

        self.assertEqual(len(programs), 1)
        self.assertEqual(programs[0]["name"], "Large Tool Pro")
        self.assertEqual(programs[0]["size_bytes"], 500_000 * 1024)
        self.assertEqual(programs[0]["modified"], "2025-06-01")
        self.assertEqual(programs[0]["explorer_target"], str(self.sample_dir))

    def test_query_filter_sort_and_session_dismiss_restore(self) -> None:
        items = [
            {
                "id": "i1",
                "category": "Installers",
                "name": "AlphaSetup.exe",
                "path": "C:\\Users\\Demo\\Downloads\\AlphaSetup.exe",
                "reason": "Old installer",
                "publisher": "",
                "size_bytes": 50 * 1024 * 1024,
                "age_days": 120.0,
            },
            {
                "id": "i2",
                "category": "Large & Old Files",
                "name": "BigMovie.mkv",
                "path": "C:\\Users\\Demo\\Videos\\BigMovie.mkv",
                "reason": "Large file",
                "publisher": "",
                "size_bytes": 900 * 1024 * 1024,
                "age_days": 15.0,
            },
            {
                "id": "i3",
                "category": "Installed Programs",
                "name": "Zed Studio",
                "path": "C:\\Program Files\\Zed",
                "reason": "Acme Software",
                "publisher": "Acme Software",
                "size_bytes": 200 * 1024 * 1024,
                "age_days": 45.0,
            },
        ]

        q1 = query_advisor_items(items, min_size_mb=100, sort_by="size_desc")
        self.assertEqual([x["id"] for x in q1["items"]], ["i2", "i3"])

        q2 = query_advisor_items(items, min_age_days=30, sort_by="age_desc")
        self.assertEqual([x["id"] for x in q2["items"]], ["i1", "i3"])

        q3 = query_advisor_items(items, search="acme")
        self.assertEqual([x["id"] for x in q3["items"]], ["i3"])

        # API dismiss & restore workflow using sandbox
        sandbox = SandboxCleanerBackend(self.root / "test_sandbox")
        tmp_db = self.root / "usage.db"
        tel = TelemetrySampler(10)
        usg = UsageTracker(db_path=tmp_db, seed_boot_uptime=False)
        try:
            api = LaptopManagerAPI(tel, usg, lambda: None, lambda: None, sandbox_cleaner=sandbox)
            scanned = api.scan_cleaner()
            before_total = scanned["summary"]["total_items"]
            first_id = scanned["items"][0]["id"]
            after_dismiss = api.dismiss_advisor_item(first_id)
            self.assertEqual(after_dismiss["summary"]["total_items"], before_total - 1)
            self.assertEqual(after_dismiss["dismissed_count"], 1)

            after_restore = api.restore_dismissed_advisor_items()
            self.assertEqual(after_restore["summary"]["total_items"], before_total)
            self.assertEqual(after_restore["dismissed_count"], 0)
        finally:
            tel.stop()
            usg.stop()

    def test_prunes_deleted_files_and_emptied_caches_automatically(self) -> None:
        sandbox = SandboxCleanerBackend(self.root / "test_sandbox_prune")
        tmp_db = self.root / "usage_prune.db"
        tel = TelemetrySampler(10)
        usg = UsageTracker(db_path=tmp_db, seed_boot_uptime=False)
        try:
            api = LaptopManagerAPI(tel, usg, lambda: None, lambda: None, sandbox_cleaner=sandbox)
            scanned = api.scan_cleaner()
            before_total = scanned["summary"]["total_items"]
            iso_item = next(it for it in scanned["items"] if it["name"] == "linux_backup_archive.iso")
            iso_path = Path(iso_item["path"])
            self.assertTrue(iso_path.exists())

            # Delete the large ISO externally (simulating user deleting in Windows File Explorer)
            iso_path.unlink()

            # Calling open_in_explorer on the deleted item reports missing=True and prunes it immediately
            exp_res = api.open_in_explorer(str(iso_path))
            self.assertFalse(exp_res["ok"])
            self.assertTrue(exp_res.get("missing"))

            after_view = api.query_advisor_view()
            self.assertEqual(after_view["summary"]["total_items"], before_total - 1)
            self.assertFalse(any(it["name"] == "linux_backup_archive.iso" for it in after_view["items"]))

            # Delete second installer externally and verify sync_cleaner_deleted removes it and updates bytes
            exe_item = next(it for it in after_view["items"] if it["name"] == "OldAppSetup_v2.1.exe")
            Path(exe_item["path"]).unlink()
            synced = api.sync_cleaner_deleted(deep=False)
            self.assertEqual(synced["removed_count"], 1)
            self.assertEqual(synced["summary"]["total_items"], before_total - 2)

            # Empty all Chrome cache files externally; deep sync removes the Chrome Cache group row
            for f in list(sandbox.cache_dir.glob("*")):
                if f.is_file():
                    f.unlink()
            deep_synced = api.sync_cleaner_deleted(deep=True)
            self.assertEqual(deep_synced["removed_count"], 1)
            self.assertFalse(any(it["name"] == "Chrome Cache" for it in deep_synced["items"]))
        finally:
            tel.stop()
            usg.stop()

    def test_persistent_ignore_custom_folder_threshold_theme_and_export(self) -> None:
        from backend.api import WinStanceAPI

        sandbox = SandboxCleanerBackend(self.root / "test_sandbox_v1")
        custom_dir = self.root / "CustomGames"
        custom_dir.mkdir(parents=True, exist_ok=True)
        (custom_dir / "huge_archive.zip").write_bytes(b"Z" * (30 * 1024 * 1024))

        tmp_db = self.root / "usage_v1.db"
        tel = TelemetrySampler(10)
        usg = UsageTracker(db_path=tmp_db, seed_boot_uptime=False)
        try:
            api = WinStanceAPI(tel, usg, lambda: None, lambda: None, sandbox_cleaner=sandbox)
            # Persistent ignore + restart API with same sandbox settings
            scanned = api.scan_cleaner()
            first = scanned["items"][0]
            api.dismiss_advisor_item(first["id"])

            api2 = WinStanceAPI(tel, usg, lambda: None, lambda: None, sandbox_cleaner=sandbox)
            dash2 = api2.get_dashboard_state()
            self.assertEqual(dash2["settings"]["ignored_advisor_count"], 1)
            scanned2 = api2.scan_cleaner()
            self.assertFalse(any(it["id"] == first["id"] for it in scanned2["items"]))

            # Restore ignored persists clearing
            restored = api2.restore_dismissed_advisor_items()
            self.assertTrue(any(it["id"] == first["id"] for it in restored["items"]))

            # Custom folder scanning + validation
            bad_add = api2.add_advisor_custom_folder("C:\\Windows\\System32")
            self.assertFalse(bad_add["ok"])
            ok_add = api2.add_advisor_custom_folder(str(custom_dir))
            self.assertTrue(ok_add["ok"])
            self.assertTrue(any(it["name"] == "huge_archive.zip" for it in ok_add["cleaner"]["items"]))

            # Threshold change + Theme + Idle + CSV export in sandbox
            th_res = api2.set_advisor_large_file_mb(25)
            self.assertTrue(th_res["ok"])
            self.assertEqual(th_res["advisor_large_file_mb"], 25)
            self.assertEqual(api2.set_theme("light")["theme"], "light")
            self.assertEqual(api2.set_idle_threshold_min(10)["idle_threshold_min"], 10)
            csv_res = api2.export_usage_csv()
            self.assertTrue(csv_res["ok"])
            self.assertTrue(Path(csv_res["path"]).exists())
            self.assertEqual(Path(csv_res["path"]).parent, sandbox.downloads_dir)
        finally:
            tel.stop()
            usg.stop()

    def test_append_cleaner_log_rotates_over_512kb(self) -> None:
        from backend.cleaner import CLEANER_LOG_MAX_BYTES, append_cleaner_log, read_cleaner_log

        self.assertEqual(CLEANER_LOG_MAX_BYTES, 512 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            log_file = tmp_dir / "cleaner.log"
            log_file.write_bytes(b"X" * (CLEANER_LOG_MAX_BYTES + 64))

            append_cleaner_log("TEST_ROTATE", "rotated cleanly", log_path=log_file)
            backup = tmp_dir / "cleaner.log.1"
            self.assertTrue(backup.exists())
            self.assertGreater(backup.stat().st_size, CLEANER_LOG_MAX_BYTES)
            self.assertLess(log_file.stat().st_size, 4096)
            lines = read_cleaner_log(limit=10, log_path=log_file)
            self.assertEqual(len(lines), 1)
            self.assertIn("TEST_ROTATE: rotated cleanly", lines[0])


if __name__ == "__main__":
    unittest.main()
