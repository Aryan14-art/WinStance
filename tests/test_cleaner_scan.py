"""Unit tests for Stage 4 read-only cleaner scanner safety, pagination, and guards."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from backend.api import LaptopManagerAPI
from backend.cleaner import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    ScanTarget,
    _set_file_created_and_modified,
    build_default_scan_targets,
    detect_running_browsers,
    detect_running_installers,
    is_reparse_or_symlink,
    list_recycle_bin,
    paginate_items,
    scan_targets,
)
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class CleanerScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.lad = self.root / "AppData" / "Local"
        self.temp_dir = self.lad / "Temp"
        self.temp_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_allowlist_covers_cache_only_never_cookies_passwords_history_site_storage(self) -> None:
        old_tmp = self.temp_dir / "old_cache.tmp"
        old_tmp.write_bytes(b"a" * 1024)
        old_time = time.time() - 90000
        os.utime(old_tmp, (old_time, old_time))

        new_tmp = self.temp_dir / "recent.tmp"
        new_tmp.write_bytes(b"b" * 512)

        chrome_prof = self.lad / "Google" / "Chrome" / "User Data" / "Default"
        chrome_cache = chrome_prof / "Cache" / "Cache_Data"
        chrome_cache.mkdir(parents=True)
        chrome_cache_file = chrome_cache / "f_0001"
        chrome_cache_file.write_bytes(b"c" * 2048)

        # Sensitive files & site storage folders that must NEVER be scanned
        for sensitive in ("Cookies", "Login Data", "History", "Bookmarks", "Web Data"):
            (chrome_prof / sensitive).write_text("sensitive", encoding="utf-8")
        for site_dir in ("Local Storage", "Session Storage", "IndexedDB", "Service Worker"):
            d = chrome_prof / site_dir
            d.mkdir(parents=True)
            (d / "site_data.ldb").write_text("sensitive", encoding="utf-8")

        ff_prof = self.lad / "Mozilla" / "Firefox" / "Profiles" / "test.default"
        ff_cache = ff_prof / "cache2" / "entries"
        ff_cache.mkdir(parents=True)
        ff_cache_file = ff_cache / "abc"
        ff_cache_file.write_bytes(b"d" * 256)

        for sensitive in ("logins.json", "key4.db", "cookies.sqlite", "places.sqlite", "webappsstore.sqlite"):
            (ff_prof / sensitive).write_text("sensitive", encoding="utf-8")
        ff_storage = ff_prof / "storage" / "default"
        ff_storage.mkdir(parents=True)
        (ff_storage / "idb.sqlite").write_text("sensitive", encoding="utf-8")

        docs = self.root / "Documents"
        dls = self.root / "Downloads"
        docs.mkdir()
        dls.mkdir()
        (docs / "notes.docx").write_text("keep", encoding="utf-8")
        (dls / "installer.exe").write_text("keep", encoding="utf-8")

        targets = build_default_scan_targets(local_app_data=self.lad, temp_dir=self.temp_dir)
        res = scan_targets(targets)
        paths = {Path(item["path"]) for item in res["items"]}

        self.assertEqual(paths, {old_tmp, new_tmp, chrome_cache_file, ff_cache_file})
        self.assertEqual(res["total_files"], 4)
        self.assertEqual(res["total_bytes"], 1024 + 512 + 2048 + 256)

        # Verify exact scanned_folders list contains only Temp and cache dirs
        folder_paths = [Path(f["path"]) for f in res["scanned_folders"]]
        self.assertEqual(set(folder_paths), {self.temp_dir, chrome_cache, ff_prof / "cache2"})

        # Verify category totals
        cats = {c["category"]: c for c in res["category_totals"]}
        self.assertEqual(cats["All"]["count"], 4)
        self.assertEqual(cats["User Temp"]["count"], 2)
        self.assertEqual(cats["User Temp"]["bytes"], 1536)
        self.assertEqual(cats["Chrome Cache"]["count"], 1)
        self.assertEqual(cats["Firefox Cache"]["count"], 1)

    def test_pagination_reviews_all_files_and_filters_categories(self) -> None:
        chrome_cache = self.lad / "Google" / "Chrome" / "User Data" / "Default" / "Cache" / "Cache_Data"
        chrome_cache.mkdir(parents=True)

        for idx in range(150):
            (self.temp_dir / f"tmp_{idx:03d}.tmp").write_bytes(b"x" * (10 + idx))
        for idx in range(85):
            (chrome_cache / f"cache_{idx:03d}").write_bytes(b"y" * (20 + idx))

        targets = build_default_scan_targets(local_app_data=self.lad, temp_dir=self.temp_dir)
        res = scan_targets(targets)
        self.assertEqual(res["total_files"], 235)
        self.assertEqual(len(res["items"]), 235)

        p1 = paginate_items(res["items"], page=1, page_size=100, category="All")
        p2 = paginate_items(res["items"], page=2, page_size=100, category="All")
        p3 = paginate_items(res["items"], page=3, page_size=100, category="All")
        self.assertEqual(p1["total_pages"], 3)
        self.assertEqual(len(p1["items"]), 100)
        self.assertEqual(len(p2["items"]), 100)
        self.assertEqual(len(p3["items"]), 35)

        seen_ids = {i["id"] for page in (p1, p2, p3) for i in page["items"]}
        self.assertEqual(len(seen_ids), 235)

        chrome_only = paginate_items(res["items"], page=1, page_size=100, category="Chrome Cache")
        self.assertEqual(chrome_only["total_matching"], 85)
        self.assertTrue(all(i["category"] == "Chrome Cache" for i in chrome_only["items"]))

    def test_dummy_shortcuts_and_reparse_junctions_skipped(self) -> None:
        (self.temp_dir / "shortcut.lnk").write_bytes(b"LNK")
        (self.temp_dir / "bookmark.url").write_text("[InternetShortcut]", encoding="utf-8")

        outside_dir = self.root / "DummyOutside"
        outside_dir.mkdir()
        outside_file = outside_dir / "do_not_touch.txt"
        outside_file.write_text("secret", encoding="utf-8")

        linked_dir = self.temp_dir / "dummy_junction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(linked_dir), str(outside_dir)],
            capture_output=True,
            text=True,
        )
        used_real_junction = proc.returncode == 0
        if not used_real_junction:
            linked_dir.mkdir()
            (linked_dir / "do_not_touch.txt").write_text("secret", encoding="utf-8")

        real_tmp = self.temp_dir / "real.tmp"
        real_tmp.write_bytes(b"x" * 100)

        real_lstat = os.lstat

        class _FakeReparseStat:
            def __init__(self, wrapped: os.stat_result) -> None:
                self._wrapped = wrapped
                self.st_mode = wrapped.st_mode
                self.st_file_attributes = (
                    getattr(wrapped, "st_file_attributes", 0) | FILE_ATTRIBUTE_REPARSE_POINT
                )

        def fake_lstat(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> object:
            res = real_lstat(path, *args, **kwargs)
            if Path(path) == linked_dir:
                return _FakeReparseStat(res)
            return res

        targets = build_default_scan_targets(local_app_data=self.lad, temp_dir=self.temp_dir)
        if used_real_junction:
            self.assertTrue(is_reparse_or_symlink(linked_dir))
            res = scan_targets(targets)
        else:
            with patch("backend.cleaner.os.lstat", side_effect=fake_lstat):
                self.assertTrue(is_reparse_or_symlink(linked_dir))
                res = scan_targets(targets)

        paths = {Path(item["path"]) for item in res["items"]}
        self.assertEqual(paths, {real_tmp})
        self.assertGreaterEqual(res["skipped_reparse"], 3)
        self.assertTrue(outside_file.exists())

    def test_detects_running_browsers(self) -> None:
        p1 = MagicMock(info={"name": "chrome.exe"})
        p2 = MagicMock(info={"name": "msedge.exe"})
        p3 = MagicMock(info={"name": "explorer.exe"})
        with patch("backend.cleaner.psutil.process_iter", return_value=[p1, p2, p3]):
            self.assertEqual(detect_running_browsers(), ["Google Chrome", "Microsoft Edge"])

    def test_real_recycle_bin_read_only(self) -> None:
        info = list_recycle_bin()
        self.assertIsInstance(info["recycle_bin_count"], int)
        self.assertGreaterEqual(info["recycle_bin_count"], 0)
        self.assertIsInstance(info["recycle_bin_items"], list)

    def test_temp_env_override_ignored_and_only_localappdata_temp_scanned(self) -> None:
        redirected = self.root / "RedirectedDriveOrDocs"
        redirected.mkdir()
        (redirected / "important.dat").write_bytes(b"keep")
        with patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": str(self.lad),
                "TEMP": str(redirected),
                "TMP": str(redirected),
                "APPDATA": str(self.root / "Roaming"),
            },
        ):
            targets = build_default_scan_targets()
        paths = [Path(t.path) for t in targets]
        self.assertEqual(paths, [self.temp_dir])
        self.assertNotIn(redirected, paths)

    def test_detects_running_installers_and_temp_24h_created_plus_modified(self) -> None:
        p1 = MagicMock(info={"name": "msiexec.exe"})
        p2 = MagicMock(info={"name": "GameSetup.exe"})
        p3 = MagicMock(info={"name": "explorer.exe"})
        with patch("backend.cleaner.psutil.process_iter", return_value=[p1, p2, p3]):
            self.assertEqual(detect_running_installers(), ["GameSetup.exe", "msiexec.exe"])

        # Extracted installer file with old modified timestamp (48h) but NEW created time (<24h)
        extracted = self.temp_dir / "extracted_old_mtime_new_ctime.tmp"
        extracted.write_bytes(b"payload")
        now = time.time()
        os.utime(extracted, (now - 172800, now - 172800))  # 48h old mtime, ctime remains ~now

        old_both = self.temp_dir / "genuinely_old.tmp"
        old_both.write_bytes(b"stale")
        _set_file_created_and_modified(old_both, now - 95_000)

        res = scan_targets([ScanTarget("User Temp", self.temp_dir)], now_ts=now)
        by_path = {Path(i["path"]): i for i in res["items"]}
        self.assertFalse(by_path[extracted]["older_than_24h"])
        self.assertTrue(by_path[extracted]["temp_protected_recent"])
        self.assertTrue(by_path[old_both]["older_than_24h"])
        self.assertFalse(by_path[old_both]["temp_protected_recent"])


if __name__ == "__main__":
    unittest.main()
