"""Unit tests for the read-only Storage Advisor scanner."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from backend.cleaner import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    _set_file_created_and_modified,
    build_cache_folder_targets,
    compute_advisor_summary,
    detect_running_browsers,
    detect_running_installers,
    is_app_protected_path,
    is_reparse_or_symlink,
    is_sensitive_browser_path,
    query_recycle_bin_summary,
    run_storage_advisor_scan,
)


class StorageAdvisorScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.lad = self.root / "LocalAppData"
        self.profile = self.root / "UserProfile"
        self.temp_dir = self.lad / "Temp"
        self.downloads = self.profile / "Downloads"
        self.desktop = self.profile / "Desktop"
        self.documents = self.profile / "Documents"
        self.videos = self.profile / "Videos"
        self.chrome_cache = self.lad / "Google" / "Chrome" / "User Data" / "Default" / "Cache" / "Cache_Data"
        for d in (self.temp_dir, self.downloads, self.desktop, self.documents, self.videos, self.chrome_cache):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_scan_discovers_installers_large_files_and_grouped_caches_without_flooding_rows(self) -> None:
        now = time.time()
        old_60d = now - (60 * 86400)

        setup_exe = self.downloads / "AppSetup_2.0.exe"
        setup_exe.write_bytes(b"E" * 2048)
        _set_file_created_and_modified(setup_exe, old_60d)

        big_iso = self.downloads / "distro_image.iso"
        big_iso.write_bytes(b"I" * 4096)
        _set_file_created_and_modified(big_iso, old_60d)

        # Seed 250 small Chrome cache files; advisor must collapse them into 1 grouped folder row
        for idx in range(250):
            (self.chrome_cache / f"f_{idx:04d}").write_bytes(b"C" * 512)

        temp_installer = self.temp_dir / "extracted_setup.msi"
        temp_installer.write_bytes(b"M" * 1024)
        _set_file_created_and_modified(temp_installer, old_60d)

        res = run_storage_advisor_scan(
            local_app_data=self.lad,
            user_profile=self.profile,
            temp_dir=self.temp_dir,
            large_file_min_bytes=3000,
            archive_min_bytes=3000,
            dev_cache_min_bytes=1,
            programs_fn=lambda: [],
            recycle_bin_fn=lambda: {"recycle_bin_count": 2, "recycle_bin_size_bytes": 10000, "recycle_bin_size_mb": 0.0},
            now_ts=now,
            log_path=self.root / "cleaner.log",
        )

        items = res["items"]
        cats = {it["category"] for it in items}
        self.assertEqual(cats, {"Installers", "Large & Old Files", "Caches & Temp"})

        chrome_rows = [it for it in items if it["name"] == "Chrome Cache"]
        self.assertEqual(len(chrome_rows), 1)
        self.assertEqual(chrome_rows[0]["kind"], "cache_folder")
        self.assertEqual(chrome_rows[0]["file_count"], 250)
        self.assertEqual(chrome_rows[0]["size_bytes"], 250 * 512)
        self.assertTrue(chrome_rows[0]["open_is_dir"])

        # Temp file promoted as Installer must NOT be double-counted against User Temp Folder in total
        temp_folder_rows = [it for it in items if it.get("is_temp_folder")]
        self.assertEqual(len(temp_folder_rows), 1)
        expected_files_and_caches = 2048 + 4096 + (250 * 512) + 1024
        self.assertEqual(res["summary"]["files_and_caches_bytes"], expected_files_and_caches)
        self.assertEqual(res["summary"]["reclaimable_total_bytes"], expected_files_and_caches + 10000)

    def test_recent_temp_installer_with_old_mtime_but_new_ctime_marked_caution(self) -> None:
        now = time.time()
        extracted = self.temp_dir / "setup_payload.msi"
        extracted.write_bytes(b"payload")
        os.utime(extracted, (now - 172800, now - 172800))  # 48h old mtime, ctime still recent

        old_both = self.temp_dir / "old_installer.msi"
        old_both.write_bytes(b"stale")
        _set_file_created_and_modified(old_both, now - 95_000)

        res = run_storage_advisor_scan(
            local_app_data=self.lad,
            user_profile=self.profile,
            temp_dir=self.temp_dir,
            large_file_min_bytes=10_000_000,
            archive_min_bytes=10_000_000,
            programs_fn=lambda: [],
            recycle_bin_fn=lambda: {"recycle_bin_count": 0, "recycle_bin_size_bytes": 0, "recycle_bin_size_mb": 0.0},
            now_ts=now,
            log_path=self.root / "cleaner.log",
        )
        by_path = {Path(i["path"]): i for i in res["items"]}
        self.assertTrue(by_path[extracted]["temp_protected_recent"])
        self.assertIn("<24h", by_path[extracted]["confidence"])
        self.assertFalse(by_path[old_both]["temp_protected_recent"])

    def test_skips_sensitive_browser_files_shortcuts_junctions_and_protected_app_dirs(self) -> None:
        (self.downloads / "shortcut.lnk").write_bytes(b"LNK")
        (self.downloads / "bookmark.url").write_text("[InternetShortcut]", encoding="utf-8")

        storage_dir = self.lad / "Google" / "Chrome" / "User Data" / "Default" / "Local Storage"
        storage_dir.mkdir(parents=True, exist_ok=True)
        secret_ls = storage_dir / "leveldb.dat"
        secret_ls.write_bytes(b"keep" * 1000)
        cookies = self.lad / "Google" / "Chrome" / "User Data" / "Default" / "Network" / "Cookies"
        cookies.parent.mkdir(parents=True, exist_ok=True)
        cookies.write_bytes(b"cookies")

        self.assertTrue(is_sensitive_browser_path(secret_ls))
        self.assertTrue(is_sensitive_browser_path(cookies))
        self.assertTrue(is_app_protected_path(self.temp_dir / "_MEI99999" / "pkg.exe"))
        self.assertTrue(is_app_protected_path(self.temp_dir / "EBWebView" / "Cache" / "data_0"))

        outside_dir = self.root / "DummyOutside"
        outside_dir.mkdir()
        outside_installer = outside_dir / "outside_setup.msi"
        outside_installer.write_bytes(b"X" * 2048)

        linked_dir = self.downloads / "dummy_junction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(linked_dir), str(outside_dir)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            self.assertTrue(is_reparse_or_symlink(linked_dir))
            res = run_storage_advisor_scan(
                local_app_data=self.lad,
                user_profile=self.profile,
                temp_dir=self.temp_dir,
                programs_fn=lambda: [],
                recycle_bin_fn=lambda: {"recycle_bin_count": 0, "recycle_bin_size_bytes": 0, "recycle_bin_size_mb": 0.0},
                log_path=self.root / "cleaner.log",
            )
            paths = {Path(it["path"]) for it in res["items"]}
            self.assertNotIn(outside_installer, paths)
            self.assertNotIn(self.downloads / "shortcut.lnk", paths)
            self.assertGreaterEqual(res["skipped_reparse"], 1)
        else:
            # Fallback fake lstat check if junction creation is restricted
            real_lstat = os.lstat
            linked_dir.mkdir()
            (linked_dir / "outside_setup.msi").write_bytes(b"X" * 2048)

            class _FakeReparse:
                def __init__(self, wrapped: os.stat_result) -> None:
                    self.st_mode = wrapped.st_mode
                    self.st_file_attributes = getattr(wrapped, "st_file_attributes", 0) | FILE_ATTRIBUTE_REPARSE_POINT

            def fake_lstat(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> object:
                r = real_lstat(path, *args, **kwargs)
                return _FakeReparse(r) if Path(path) == linked_dir else r

            with patch("backend.cleaner.os.lstat", side_effect=fake_lstat):
                res = run_storage_advisor_scan(
                    local_app_data=self.lad,
                    user_profile=self.profile,
                    temp_dir=self.temp_dir,
                    programs_fn=lambda: [],
                    recycle_bin_fn=lambda: {"recycle_bin_count": 0, "recycle_bin_size_bytes": 0, "recycle_bin_size_mb": 0.0},
                    log_path=self.root / "cleaner.log",
                )
            paths = {Path(it["path"]) for it in res["items"]}
            self.assertNotIn(linked_dir / "outside_setup.msi", paths)

    def test_temp_env_override_ignored_for_cache_targets(self) -> None:
        redirected = self.root / "RedirectedDrive"
        redirected.mkdir()
        (redirected / "keep.dat").write_bytes(b"keep")
        with patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.lad),
                "USERPROFILE": str(self.profile),
                "TEMP": str(redirected),
                "TMP": str(redirected),
            },
        ):
            targets = build_cache_folder_targets()
        target_paths = [Path(t.path) for t in targets]
        self.assertIn(self.temp_dir, target_paths)
        self.assertNotIn(redirected, target_paths)

    def test_detects_running_browsers_and_installers_and_recycle_bin_summary(self) -> None:
        p1 = MagicMock(info={"name": "chrome.exe"})
        p2 = MagicMock(info={"name": "msiexec.exe"})
        p3 = MagicMock(info={"name": "GameSetup.exe"})
        with patch("backend.cleaner.psutil.process_iter", return_value=[p1, p2, p3]):
            self.assertEqual(detect_running_browsers(), ["Google Chrome"])
            self.assertEqual(detect_running_installers(), ["GameSetup.exe", "msiexec.exe"])

        rbin = query_recycle_bin_summary()
        self.assertIn("recycle_bin_count", rbin)
        self.assertGreaterEqual(rbin["recycle_bin_size_bytes"], 0)
        summary = compute_advisor_summary([], recycle_bin=rbin)
        self.assertEqual(summary["recycle_bin_count"], rbin["recycle_bin_count"])


if __name__ == "__main__":
    unittest.main()
