"""Security & safety audit tests for Stage 5 cleaner (sandbox files & mocked bin only)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from backend import cleaner as cleaner_mod
from backend.api import LaptopManagerAPI
from backend.cleaner import (
    E_ABORT,
    FILE_ATTRIBUTE_REPARSE_POINT,
    S_OK,
    TSF_DELETE_RECYCLE_IF_POSSIBLE,
    SandboxCleanerBackend,
    ScanTarget,
    _is_within_approved_roots,
    _set_file_created_and_modified,
    check_recycle_bin_enabled_for_path,
    delete_cleaner_items,
    evaluate_pre_delete_flags,
    move_to_recycle_bin_strict,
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
                patch("backend.cleaner.move_to_recycle_bin_strict", side_effect=AssertionError("real COM recycle called")),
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

                del_res = api.delete_selected([scan_view["items"][0]["id"]])
                self.assertEqual(del_res["moved_count"], 1)
                self.assertEqual(self.sandbox.list_bin()["recycle_bin_count"], 1)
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
        now = time.time()
        old_ts = now - 95_000
        modified_file = self.sandbox.temp_dir / "modified_after_scan.tmp"
        modified_file.write_bytes(b"v1" * 20)
        _set_file_created_and_modified(modified_file, old_ts)
        replaced_with_dir = self.sandbox.temp_dir / "replaced_with_dir.tmp"
        replaced_with_dir.write_bytes(b"file" * 10)
        _set_file_created_and_modified(replaced_with_dir, old_ts)

        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)], now_ts=now)
        items = scan["items"]
        mod_id = next(i["id"] for i in items if Path(i["path"]) == modified_file)
        dir_id = next(i["id"] for i in items if Path(i["path"]) == replaced_with_dir)

        # Mutate file contents/size (keeping timestamps old) and replace second file with a directory AFTER scan
        modified_file.write_bytes(b"v2-changed-content" * 30)
        _set_file_created_and_modified(modified_file, old_ts)
        replaced_with_dir.unlink()
        replaced_with_dir.mkdir()
        (replaced_with_dir / "inner.txt").write_text("keep", encoding="utf-8")

        res = delete_cleaner_items(
            item_ids=[mod_id, dir_id],
            scanned_items=items,
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.temp_dir, self.sandbox.cache_dir],
            now_ts=now,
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
        now = time.time()
        old_ts = now - 95_000
        locked = self.sandbox.temp_dir / "locked.tmp"
        locked.write_bytes(b"L" * 100)
        _set_file_created_and_modified(locked, old_ts)
        changed = self.sandbox.temp_dir / "changed.tmp"
        changed.write_bytes(b"C" * 100)
        _set_file_created_and_modified(changed, old_ts)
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

        # Mutate changed file after scan (keeping timestamps old so changed-after-scan triggers)
        changed.write_bytes(b"C" * 250)
        _set_file_created_and_modified(changed, old_ts)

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
                now_ts=now,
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

    def test_empty_permanently_and_legacy_send2trash_removed(self) -> None:
        html = Path("ui/index.html").read_text(encoding="utf-8")
        js = Path("ui/app.js").read_text(encoding="utf-8")
        cleaner_src = Path("backend/cleaner.py").read_text(encoding="utf-8")
        self.assertNotIn("Empty Permanently", html)
        self.assertNotIn("btn-confirm-empty-bin", html)
        self.assertNotIn("bin-modal", html)
        self.assertNotIn("empty_recycle_bin", js)
        self.assertNotIn("SHEmptyRecycleBinW", cleaner_src)
        self.assertNotIn("send2trash", cleaner_src)

    def test_pre_delete_sink_aborts_without_recycle_flag_and_bin_disabled_refused(self) -> None:
        # 1. PreDeleteItem decision helper aborts unless TSF_DELETE_RECYCLE_IF_POSSIBLE is set
        hr_no_recycle, msg_no_recycle = evaluate_pre_delete_flags(0x202)
        self.assertEqual(hr_no_recycle, E_ABORT)
        self.assertIn("TSF_DELETE_RECYCLE_IF_POSSIBLE", msg_no_recycle or "")

        hr_ok, msg_ok = evaluate_pre_delete_flags(0x202 | TSF_DELETE_RECYCLE_IF_POSSIBLE)
        self.assertEqual(hr_ok, S_OK)
        self.assertIsNone(msg_ok)

        # 2. BitBucket registry disabled check refuses before calling COM IFileOperation
        test_file = self.sandbox.temp_dir / "old_test.tmp"
        test_file.write_bytes(b"data")

        fake_key = MagicMock()
        fake_key.__enter__.return_value = fake_key
        with (
            patch("backend.cleaner.kernel32.GetDriveTypeW", return_value=3),
            patch("backend.cleaner.kernel32.GetVolumePathNameW", return_value=0),
            patch(
                "backend.cleaner.kernel32.GetVolumeNameForVolumeMountPointW",
                side_effect=lambda _m, buf, _l: setattr(buf, "value", r"\\?\Volume{11111111-2222-3333-4444-555555555555}" + "\\") or 1,
            ),
            patch("backend.cleaner.winreg.OpenKey", return_value=fake_key),
            patch("backend.cleaner.winreg.QueryValueEx", return_value=(1, 4)),  # NukeOnDelete = 1
        ):
            ok_bin, err_bin = check_recycle_bin_enabled_for_path(test_file, 4)
            self.assertFalse(ok_bin)
            self.assertIn("Recycle Bin disabled", err_bin or "")

        # Non-fixed drive refused
        with patch("backend.cleaner.kernel32.GetDriveTypeW", return_value=2):
            ok_rem, err_rem = check_recycle_bin_enabled_for_path(test_file, 4)
            self.assertFalse(ok_rem)
            self.assertIn("non-fixed drive", err_rem or "")

        # 3. delete_cleaner_items refuses when bin_policy_fn returns disabled without touching file
        now = time.time()
        _set_file_created_and_modified(test_file, now - 95_000)
        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)], now_ts=now)
        tid = next(i["id"] for i in scan["items"] if Path(i["path"]) == test_file)
        with (
            patch("os.unlink", side_effect=AssertionError("os.unlink forbidden")),
            patch("os.remove", side_effect=AssertionError("os.remove forbidden")),
        ):
            res = delete_cleaner_items(
                item_ids=[tid],
                scanned_items=scan["items"],
                trash_fn=self.sandbox.move_to_mock_bin,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.temp_dir],
                bin_policy_fn=lambda _p, _s: (False, "Recycle Bin disabled for drive C:\\"),
                now_ts=now,
            )
        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["failed_count"], 1)
        self.assertTrue(test_file.exists())

        # 4. Real COM IFileOperation + PreDeleteItem sink cleanly aborts on force_abort without deleting file
        with self.assertRaises(PermissionError):
            move_to_recycle_bin_strict(
                str(test_file),
                size_bytes=4,
                bin_policy_fn=lambda _p, _s: (True, None),
                force_abort_after_flag_check=True,
            )
        self.assertTrue(test_file.exists())

    def test_temp_24h_created_or_modified_enforced_on_delete(self) -> None:
        now = time.time()
        old_ts = now - 172_800  # 48h ago

        # File A: old mtime (48h), NEW ctime (<24h) -> extracted installer payload -> MUST SKIP
        a = self.sandbox.temp_dir / "extracted_new_ctime.tmp"
        a.write_bytes(b"AAAA")
        os.utime(a, (old_ts, old_ts))

        # File B: old ctime (48h) AND old mtime (48h) -> eligible to move
        b = self.sandbox.temp_dir / "old_both.tmp"
        b.write_bytes(b"BBBB")
        _set_file_created_and_modified(b, old_ts)

        # File C: old ctime (48h) then modified recently (<24h) -> MUST SKIP
        c = self.sandbox.temp_dir / "touched_new_mtime.tmp"
        c.write_bytes(b"CCCC")
        _set_file_created_and_modified(c, old_ts)
        os.utime(c, (now - 100, now - 100))

        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)], now_ts=now)
        by_p = {Path(i["path"]): i["id"] for i in scan["items"]}

        res = delete_cleaner_items(
            item_ids=[by_p[a], by_p[b], by_p[c]],
            scanned_items=scan["items"],
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.temp_dir],
            now_ts=now,
        )
        self.assertEqual(res["moved_count"], 1)
        self.assertEqual(res["skipped_count"], 2)
        self.assertEqual(res["skipped_reasons"], {"Temp file newer than 24h (created or modified)": 2})
        self.assertTrue(a.exists())
        self.assertFalse(b.exists())
        self.assertTrue(c.exists())

    def test_ancestor_junctions_and_long_path_or_unknown_in_use_skipped(self) -> None:
        # 1. Ancestor folder ABOVE matching_root having a reparse point must still be blocked
        nested_root = self.sandbox.temp_dir / "AncestorDir" / "SubRoot"
        nested_root.mkdir(parents=True)
        old_f = nested_root / "old.tmp"
        old_f.write_bytes(b"ok")
        ancestor = self.sandbox.temp_dir / "AncestorDir"

        with patch(
            "backend.cleaner.is_reparse_or_symlink",
            side_effect=lambda p: Path(p) == ancestor,
        ):
            ok, err = _is_within_approved_roots(old_f, [nested_root.resolve()])
            self.assertFalse(ok)
            self.assertIn("junction", (err or "").lower())

        # 2. Long path CreateFileW probe uses \\?\ prefix and skips if in-use status is indeterminate
        now = time.time()
        _set_file_created_and_modified(old_f, now - 95_000)
        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)], now_ts=now)
        fid = next(i["id"] for i in scan["items"] if Path(i["path"]) == old_f)

        seen_paths: list[str] = []

        def fake_create_file(lp_path, *_args):
            seen_paths.append(str(lp_path))
            return wintypes.HANDLE(-1).value

        with (
            patch("backend.cleaner.kernel32.CreateFileW", side_effect=fake_create_file),
            patch("backend.cleaner.kernel32.GetLastError", return_value=5),  # ERROR_ACCESS_DENIED (indeterminate)
        ):
            res = delete_cleaner_items(
                item_ids=[fid],
                scanned_items=scan["items"],
                trash_fn=self.sandbox.move_to_mock_bin,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.temp_dir],
                now_ts=now,
            )
        self.assertEqual(res["moved_count"], 0)
        self.assertEqual(res["skipped_count"], 1)
        self.assertTrue(any("In-use check indeterminate" in k for k in res["skipped_reasons"]))
        self.assertTrue(seen_paths[0].startswith("\\\\?\\"))
        self.assertTrue(old_f.exists())

    def test_select_all_in_view_scoping_excludes_protected_and_links(self) -> None:
        from unittest.mock import MagicMock

        now = time.time()
        old_ts = now - 95_000

        # Seed 120 old Chrome Cache files (>1 page) + 3 recent protected Temp files + 2 old Temp files + 1 shortcut
        for i in range(120):
            p = self.sandbox.cache_dir / f"cache_{i:03d}.bin"
            p.write_bytes(b"C" * 512)
            _set_file_created_and_modified(p, old_ts)
        for i in range(3):
            p = self.sandbox.temp_dir / f"recent_{i}.tmp"
            p.write_bytes(b"R" * 128)
        for i in range(2):
            p = self.sandbox.temp_dir / f"old_{i}.tmp"
            p.write_bytes(b"O" * 256)
            _set_file_created_and_modified(p, old_ts)
        (self.sandbox.temp_dir / "ignored_link.lnk").write_bytes(b"LNK")

        api = LaptopManagerAPI(
            telemetry=MagicMock(),
            usage_tracker=MagicMock(),
            on_minimize=lambda: None,
            on_hide_to_tray=lambda: None,
            sandbox_cleaner=self.sandbox,
        )
        scan_view = api.scan_cleaner(page_size=100)
        # Verify exact accounting: Eligible + Protected/too recent == Found
        self.assertEqual(
            scan_view["eligible_total"] + scan_view["protected_recent_total"],
            scan_view["total_files"],
        )
        self.assertEqual(scan_view["protected_recent_total"], 4)  # 3 added + 1 seeded dummy_recent_build.tmp
        self.assertGreaterEqual(scan_view["eligible_matching_count"], 124)

        # Select all in 'All' view spans both pages and excludes recent Temp + .lnk
        sel_all = api.select_cleaner_view(category="All", older_than_24h=False)
        selected_ids = {it["id"] for it in sel_all["items"]}
        self.assertEqual(sel_all["count"], scan_view["eligible_matching_count"])
        for it in api._last_cleaner_full["items"]:
            if it["temp_protected_recent"]:
                self.assertNotIn(it["id"], selected_ids)

        # Filter to 'User Temp' + 'Older than 24h' selects ONLY the old Temp files (2 added + 1 seeded)
        sel_temp_old = api.select_cleaner_view(category="User Temp", older_than_24h=True)
        self.assertEqual(sel_temp_old["count"], 3)

    def test_bin_capacity_refusal_and_batched_cancel_and_systemic_stop(self) -> None:
        import threading
        from backend.cleaner import check_recycle_bin_batch_capacity, delete_cleaner_items_batched

        now = time.time()
        old_ts = now - 95_000
        created: list[Path] = []
        for i in range(600):
            p = self.sandbox.cache_dir / f"batch_{i:03d}.bin"
            p.write_bytes(b"X" * 1024)
            _set_file_created_and_modified(p, old_ts)
            created.append(p)

        scan = scan_targets([ScanTarget("Chrome Cache", self.sandbox.cache_dir)], now_ts=now)
        ids = [i["id"] for i in scan["items"] if Path(i["path"]).name.startswith("batch_")]
        self.assertEqual(len(ids), 600)

        # 1. Recycle Bin capacity refusal stops BEFORE moving any file
        tiny_bin_info = lambda _p: {
            "mount_root": "C:\\",
            "enabled": True,
            "max_capacity_bytes": 500_000,
            "used_bytes": 200_000,
            "free_capacity_bytes": 300_000,
            "error": None,
        }
        refused = delete_cleaner_items_batched(
            item_ids=ids,
            scanned_items=scan["items"],
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.cache_dir],
            bin_info_fn=tiny_bin_info,
            now_ts=now,
        )
        self.assertFalse(refused["ok"])
        self.assertTrue(refused["blocked_by_capacity"])
        self.assertEqual(refused["moved_count"], 0)
        self.assertTrue(all(p.exists() for p in created))

        # 2. Systemic failure (bin disabled) stops immediately without permanent deletion
        with (
            patch("os.unlink", side_effect=AssertionError("os.unlink forbidden")),
            patch("os.remove", side_effect=AssertionError("os.remove forbidden")),
        ):
            sys_res = delete_cleaner_items_batched(
                item_ids=ids,
                scanned_items=scan["items"],
                trash_fn=self.sandbox.move_to_mock_bin,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.cache_dir],
                bin_policy_fn=lambda _p, _s: (False, "Recycle Bin disabled for drive C:\\ (NukeOnDelete=1)"),
                bin_info_fn=lambda _p: {"mount_root": "C:\\", "enabled": True, "max_capacity_bytes": 10**9, "used_bytes": 0, "free_capacity_bytes": 10**9},
                now_ts=now,
            )
        self.assertTrue(sys_res["systemic_stopped"])
        self.assertEqual(sys_res["moved_count"], 0)
        self.assertEqual(sys_res["failed_count"] + sys_res["cancelled_remaining"], 600)

        # 3. Cancel mid-way after batch #1 (batch_size=250) stops cleanly and logs batch
        cancel_ev = threading.Event()
        prog_seen: list[dict] = []

        def on_prog(p: dict) -> None:
            prog_seen.append(p)
            if p["processed"] >= 250:
                cancel_ev.set()

        big_bin = lambda _p: {"mount_root": "C:\\", "enabled": True, "max_capacity_bytes": 10**9, "used_bytes": 0, "free_capacity_bytes": 10**9}
        canc_res = delete_cleaner_items_batched(
            item_ids=ids,
            scanned_items=scan["items"],
            batch_size=250,
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
            allowed_roots=[self.sandbox.cache_dir],
            bin_info_fn=big_bin,
            cancel_event=cancel_ev,
            progress_cb=on_prog,
            now_ts=now,
        )
        self.assertTrue(canc_res["cancelled"])
        self.assertEqual(canc_res["moved_count"], 250)
        self.assertEqual(canc_res["cancelled_remaining"], 350)
        self.assertEqual(canc_res["moved_count"] + canc_res["skipped_count"] + canc_res["failed_count"] + canc_res["cancelled_remaining"], 600)
        self.assertIn("BATCH_MOVE_TO_BIN", self.sandbox.log_path.read_text(encoding="utf-8"))

    def test_large_scale_27000_mock_files_time_and_memory(self) -> None:
        import tracemalloc
        from unittest.mock import MagicMock
        from backend.cleaner import CLEANER_BATCH_SIZE, delete_cleaner_items_batched, paginate_items

        now = time.time()
        old_ts = now - 100_000
        tracemalloc.start()
        t0 = time.perf_counter()

        items = []
        for i in range(27_000):
            is_temp_recent = i < 2_000
            cat = "User Temp" if i < 6_000 else ("Chrome Cache" if i < 18_000 else "Brave Cache")
            items.append(
                {
                    "id": f"id_{i:05d}",
                    "category": cat,
                    "path": str(self.sandbox.cache_dir / f"mock_{i:05d}.bin"),
                    "size_bytes": 4096,
                    "modified": "2026-12-01 10:00",
                    "mtime_ts": now - 60 if is_temp_recent else old_ts,
                    "ctime_ts": now - 60 if is_temp_recent else old_ts,
                    "older_than_24h": not is_temp_recent,
                    "temp_protected_recent": is_temp_recent,
                }
            )

        api = LaptopManagerAPI(
            telemetry=MagicMock(),
            usage_tracker=MagicMock(),
            on_minimize=lambda: None,
            on_hide_to_tray=lambda: None,
            sandbox_cleaner=self.sandbox,
        )
        api._last_cleaner_full = {
            "mode": "Sandbox Test Mode",
            "running_browsers": [],
            "running_installers": [],
            "items": items,
            "total_files": 27_000,
            "eligible_total": 25_000,
            "protected_recent_total": 2_000,
            "total_bytes": 27_000 * 4096,
            "category_totals": [{"category": "All", "count": 27_000, "bytes": 27_000 * 4096}],
            "scanned_folders": [],
            "skipped_reparse": 0,
            "skipped_inaccessible": 0,
        }

        page1 = api.get_cleaner_page(page=1, page_size=100, category="All", older_than_24h=False)
        sel = api.select_cleaner_view(category="All", older_than_24h=False)
        self.assertEqual(page1["eligible_matching_count"], 25_000)
        self.assertEqual(sel["count"], 25_000)

        # Simulate batched move across all 25,000 eligible mock files (batches of 250)
        moved_calls = 0

        def fast_move(_p: str) -> None:
            nonlocal moved_calls
            moved_calls += 1

        fake_st = os.stat_result((0o100666, 1, 1, 1, 0, 0, 4096, old_ts, old_ts, old_ts))
        with (
            patch("backend.cleaner._has_no_reparse_ancestors", return_value=True),
            patch("backend.cleaner.os.lstat", return_value=fake_st),
            patch("backend.cleaner._is_within_approved_roots", return_value=(True, None)),
            patch("backend.cleaner._probe_file_in_use", return_value=(False, None)),
        ):
            res = delete_cleaner_items_batched(
                item_ids=[x["id"] for x in sel["items"]],
                scanned_items=items,
                batch_size=CLEANER_BATCH_SIZE,
                trash_fn=fast_move,
                log_path=self.sandbox.log_path,
                allowed_roots=[self.sandbox.cache_dir, self.sandbox.temp_dir],
                bin_info_fn=lambda _p: {"mount_root": "C:\\", "enabled": True, "max_capacity_bytes": 10**10, "used_bytes": 0, "free_capacity_bytes": 10**10},
                now_ts=now,
            )
        elapsed = time.perf_counter() - t0
        cur_mem, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertTrue(res["ok"])
        self.assertEqual(res["moved_count"], 25_000)
        self.assertEqual(res["total_batches"], 100)
        self.assertEqual(moved_calls, 25_000)
        print(
            f"BENCH_27K: total_items=27000 eligible=25000 batches=100 "
            f"elapsed_s={elapsed:.3f} peak_mem_mb={peak_mem / (1024*1024):.2f}",
            flush=True,
        )


if __name__ == "__main__":
    unittest.main()
