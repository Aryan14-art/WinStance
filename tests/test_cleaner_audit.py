"""Security & safety audit tests for Stage 5 cleaner (sandbox files & mocked bin only)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from backend.api import LaptopManagerAPI
from backend.cleaner import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    SandboxCleanerBackend,
    ScanTarget,
    delete_cleaner_items,
    scan_targets,
)
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class CleanerAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.sandbox_root = self.root / "test_sandbox"
        self.sandbox = SandboxCleanerBackend(self.sandbox_root)
        self.outside_dir = self.root / "OutsideRealFiles"
        self.outside_dir.mkdir(parents=True)
        self.outside_file = self.outside_dir / "keep_me.txt"
        self.outside_file.write_text("important user file", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sandbox_mode_never_touches_real_files_or_real_recycle_bin(self) -> None:
        tmp_db = self.sandbox_root / "audit_usage.db"
        telemetry = TelemetrySampler(10)
        usage = UsageTracker(db_path=tmp_db, seed_boot_uptime=False)
        try:
            with (
                patch("backend.cleaner.send2trash", side_effect=AssertionError("real send2trash called")),
                patch("backend.cleaner._default_empty_recycle_bin", side_effect=AssertionError("real SHEmptyRecycleBin called")),
                patch("backend.cleaner.list_recycle_bin", side_effect=AssertionError("real list_recycle_bin called")),
                patch("backend.cleaner.build_default_scan_targets", side_effect=AssertionError("real scan targets called")),
            ):
                api = LaptopManagerAPI(
                    telemetry=telemetry,
                    usage_tracker=usage,
                    on_minimize=lambda: None,
                    on_hide_to_tray=lambda: None,
                    sandbox_cleaner=self.sandbox,
                )
                dash = api.get_dashboard_state()
                self.assertTrue(dash["cleaner"]["sandbox_mode"])
                scan_view = api.scan_cleaner()
                self.assertEqual(scan_view["total_files"], 4)
                bin_view = api.get_recycle_bin()
                self.assertEqual(bin_view["recycle_bin_count"], 0)

                del_res = api.delete_selected([scan_view["items"][0]["id"]])
                self.assertEqual(del_res["moved_count"], 1)

                empty_res = api.empty_recycle_bin()
                self.assertEqual(empty_res["emptied_count"], 1)
                self.assertTrue(self.outside_file.exists())
        finally:
            telemetry.stop()
            usage.stop()

    def test_blocks_paths_outside_approved_folders(self) -> None:
        forged_item = {
            "id": "forged-outside",
            "category": "User Temp",
            "path": str(self.outside_file),
            "size_bytes": self.outside_file.stat().st_size,
            "mtime_ts": self.outside_file.stat().st_mtime,
        }
        res = delete_cleaner_items(
            item_ids=["forged-outside"],
            scanned_items=[forged_item],
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
        )
        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["failed_count"], 1)
        self.assertIn("Outside approved folders", res["failed_reasons"])
        self.assertTrue(self.outside_file.exists())

    def test_blocks_dot_dot_traversal(self) -> None:
        traversal_path = os.path.join(str(self.sandbox.temp_dir), "..", "..", "OutsideRealFiles", "keep_me.txt")
        forged_item = {
            "id": "forged-dotdot",
            "category": "User Temp",
            "path": traversal_path,
            "size_bytes": self.outside_file.stat().st_size,
            "mtime_ts": self.outside_file.stat().st_mtime,
        }
        res = delete_cleaner_items(
            item_ids=["forged-dotdot"],
            scanned_items=[forged_item],
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
        )
        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["failed_count"], 1)
        self.assertIn("Path traversal ('..') blocked", res["failed_reasons"])
        self.assertTrue(self.outside_file.exists())

    def test_blocks_shortcuts_and_junctions_on_recheck(self) -> None:
        lnk = self.sandbox.temp_dir / "link.lnk"
        lnk.write_bytes(b"LNK")
        junc_file = self.sandbox.temp_dir / "reparse_target.tmp"
        junc_file.write_bytes(b"rep")

        items = [
            {
                "id": "lnk-1",
                "category": "User Temp",
                "path": str(lnk),
                "size_bytes": 3,
                "mtime_ts": lnk.stat().st_mtime,
            },
            {
                "id": "junc-1",
                "category": "User Temp",
                "path": str(junc_file),
                "size_bytes": 3,
                "mtime_ts": junc_file.stat().st_mtime,
            },
        ]

        real_lstat = os.lstat

        class _FakeReparseStat:
            def __init__(self, wrapped: os.stat_result) -> None:
                self.st_mode = wrapped.st_mode
                self.st_size = wrapped.st_size
                self.st_mtime = wrapped.st_mtime
                self.st_file_attributes = getattr(wrapped, "st_file_attributes", 0) | FILE_ATTRIBUTE_REPARSE_POINT

        def fake_lstat(p: os.PathLike[str] | str, *args: object, **kwargs: object) -> object:
            r = real_lstat(p, *args, **kwargs)
            if Path(p) == junc_file:
                return _FakeReparseStat(r)
            return r

        with (
            patch("backend.cleaner.os.lstat", side_effect=fake_lstat),
            patch("os.unlink", side_effect=AssertionError("must not permanently unlink")),
            patch("os.remove", side_effect=AssertionError("must not permanently remove")),
        ):
            res = delete_cleaner_items(
                item_ids=["lnk-1", "junc-1"],
                scanned_items=items,
                trash_fn=self.sandbox.move_to_mock_bin,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
            )

        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["skipped_count"], 2)
        self.assertIn("Shortcut file (.lnk/.url)", res["skipped_reasons"])
        self.assertIn("Link or junction", res["skipped_reasons"])
        self.assertTrue(lnk.exists())
        self.assertTrue(junc_file.exists())

    def test_skips_files_changed_or_replaced_after_scan(self) -> None:
        modified_file = self.sandbox.temp_dir / "modified_after_scan.tmp"
        modified_file.write_bytes(b"v1" * 20)
        replaced_with_dir = self.sandbox.temp_dir / "replaced_with_dir.tmp"
        replaced_with_dir.write_bytes(b"file" * 10)

        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)])
        items = scan["items"]
        mod_id = next(i["id"] for i in items if Path(i["path"]) == modified_file)
        dir_id = next(i["id"] for i in items if Path(i["path"]) == replaced_with_dir)

        # Mutate file contents/size and replace second file with a directory AFTER scan
        modified_file.write_bytes(b"v2-changed-content" * 30)
        replaced_with_dir.unlink()
        replaced_with_dir.mkdir()
        (replaced_with_dir / "inner.txt").write_text("keep", encoding="utf-8")

        res = delete_cleaner_items(
            item_ids=[mod_id, dir_id],
            scanned_items=items,
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
        )

        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["skipped_count"], 2)
        self.assertIn("Changed or replaced after scan", res["skipped_reasons"])
        self.assertIn("Replaced by directory", res["skipped_reasons"])
        self.assertTrue(modified_file.exists())
        self.assertTrue((replaced_with_dir / "inner.txt").exists())

    def test_failed_move_never_falls_back_to_permanent_deletion(self) -> None:
        target_file = self.sandbox.temp_dir / "dummy_shader_cache.tmp"
        self.assertTrue(target_file.exists())
        scan = self.sandbox.scan()
        item = next(i for i in scan["items"] if Path(i["path"]) == target_file)

        def failing_mover(_path: str) -> None:
            raise PermissionError("Simulated Recycle Bin move failure")

        with (
            patch("os.unlink", side_effect=AssertionError("os.unlink fallback forbidden")),
            patch("os.remove", side_effect=AssertionError("os.remove fallback forbidden")),
            patch("shutil.rmtree", side_effect=AssertionError("shutil.rmtree fallback forbidden")),
        ):
            res = delete_cleaner_items(
                item_ids=[item["id"]],
                scanned_items=scan["items"],
                trash_fn=failing_mover,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
            )

        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["failed_count"], 1)
        self.assertTrue(any(k.startswith("Move failed:") for k in res["failed_reasons"]))
        self.assertTrue(target_file.exists())

    def test_combined_counts_moved_skipped_failed_with_reasons(self) -> None:
        locked = self.sandbox.temp_dir / "locked.tmp"
        locked.write_bytes(b"L" * 100)
        changed = self.sandbox.temp_dir / "changed.tmp"
        changed.write_bytes(b"C" * 100)
        ok_file = self.sandbox.temp_dir / "dummy_shader_cache.tmp"

        scan = self.sandbox.scan()
        items = list(scan["items"])
        ok_id = next(i["id"] for i in items if Path(i["path"]) == ok_file)
        locked_id = next(i["id"] for i in items if Path(i["path"]) == locked)
        changed_id = next(i["id"] for i in items if Path(i["path"]) == changed)

        # Inject one outside file
        items.append(
            {
                "id": "outside-1",
                "category": "User Temp",
                "path": str(self.outside_file),
                "size_bytes": self.outside_file.stat().st_size,
                "mtime_ts": self.outside_file.stat().st_mtime,
            }
        )

        # Mutate changed file after scan
        changed.write_bytes(b"C" * 250)

        # Hold exclusive lock on locked file
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        handle = k32.CreateFileW(str(locked), 0xC0000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        try:
            res = delete_cleaner_items(
                item_ids=[ok_id, locked_id, changed_id, "outside-1"],
                scanned_items=items,
                trash_fn=self.sandbox.move_to_mock_bin,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
            )
        finally:
            k32.CloseHandle(handle)

        self.assertEqual(res["moved_count"], 1)
        self.assertEqual(res["skipped_count"], 2)
        self.assertEqual(res["skipped_reasons"], {"File in use": 1, "Changed or replaced after scan": 1})
        self.assertEqual(res["failed_count"], 1)
        self.assertEqual(res["failed_reasons"], {"Outside approved folders": 1})
        self.assertFalse(ok_file.exists())
        self.assertTrue(locked.exists())
        self.assertTrue(changed.exists())
        self.assertTrue(self.outside_file.exists())

    def test_blocks_app_files_webview_and_pyinstaller_mei_temp_folders(self) -> None:
        mei_dir = self.sandbox.temp_dir / "_MEI12345"
        mei_dir.mkdir()
        mei_file = mei_dir / "python312.dll"
        mei_file.write_bytes(b"dll")

        wv_dir = self.sandbox.temp_dir / "tmpabc123" / "EBWebView"
        wv_dir.mkdir(parents=True)
        wv_file = wv_dir / "Ruleset Data"
        wv_file.write_bytes(b"rules")
        wv_top = self.sandbox.temp_dir / "tmpabc123" / "lock.txt"
        wv_top.write_bytes(b"lock")

        safe_file = self.sandbox.temp_dir / "safe_cache.tmp"
        safe_file.write_bytes(b"ok")

        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)])
        scanned_paths = {Path(i["path"]) for i in scan["items"]}
        self.assertNotIn(mei_file, scanned_paths)
        self.assertNotIn(wv_file, scanned_paths)
        self.assertNotIn(wv_top, scanned_paths)
        self.assertIn(safe_file, scanned_paths)

        # Also block crafted delete requests targeting _MEI* or EBWebView even if injected
        injected = [
            {
                "id": "mei-1",
                "category": "User Temp",
                "path": str(mei_file),
                "size_bytes": mei_file.stat().st_size,
                "mtime_ts": mei_file.stat().st_mtime,
            },
            {
                "id": "wv-1",
                "category": "User Temp",
                "path": str(wv_file),
                "size_bytes": wv_file.stat().st_size,
                "mtime_ts": wv_file.stat().st_mtime,
            },
        ]
        res = delete_cleaner_items(
            item_ids=["mei-1", "wv-1"],
            scanned_items=injected,
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.temp_dir],
        )
        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["failed_count"], 2)
        self.assertEqual(res["failed_reasons"], {"Protected app path": 2})
        self.assertTrue(mei_file.exists())
        self.assertTrue(wv_file.exists())


if __name__ == "__main__":
    unittest.main()
