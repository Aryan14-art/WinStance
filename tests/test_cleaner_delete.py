"""Unit tests for Stage 5 cleaner deletion, tested strictly on dummy folders & mocked bin."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import tempfile
import time
import unittest

from backend import cleaner as cleaner_mod
from backend.api import LaptopManagerAPI
from backend.cleaner import (
    SandboxCleanerBackend,
    ScanTarget,
    _set_file_created_and_modified,
    delete_cleaner_items,
    is_file_in_use,
    read_cleaner_log,
    scan_targets,
)
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class CleanerDeleteSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.sandbox_root = Path(self._tmpdir.name) / "test_sandbox"
        self.sandbox = SandboxCleanerBackend(self.sandbox_root)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_deletes_only_ticked_dummy_files_to_mocked_bin_and_logs(self) -> None:
        scan = self.sandbox.scan()
        self.assertEqual(scan["total_files"], 4)
        items = scan["items"]

        # Tick only 2 of the 4 dummy files
        ticked = [items[0]["id"], items[2]["id"]]
        unticked_paths = [Path(items[1]["path"]), Path(items[3]["path"])]
        ticked_paths = [Path(items[0]["path"]), Path(items[2]["path"])]

        res = delete_cleaner_items(
            item_ids=ticked,
            scanned_items=items,
            trash_fn=self.sandbox.move_to_mock_bin,
            log_path=self.sandbox.log_path,
        )

        self.assertTrue(res["ok"])
        self.assertEqual(res["deleted_count"], 2)
        self.assertEqual(res["skipped_in_use"], 0)

        # Ticked files moved out of dummy folder into mocked bin; unticked stay untouched
        for p in ticked_paths:
            self.assertFalse(p.exists())
        for p in unticked_paths:
            self.assertTrue(p.exists())

        bin_state = self.sandbox.list_bin()
        self.assertEqual(bin_state["recycle_bin_count"], 2)

        log_lines = read_cleaner_log(log_path=self.sandbox.log_path)
        self.assertTrue(any("MOVED_TO_BIN" in line for line in log_lines))
        self.assertTrue(any("SUMMARY_MOVE_TO_BIN" in line for line in log_lines))

    def test_skips_file_in_use_and_logs(self) -> None:
        now = time.time()
        locked_file = self.sandbox.temp_dir / "locked_in_use.tmp"
        locked_file.write_bytes(b"locked" * 50)
        _set_file_created_and_modified(locked_file, now - 95_000)

        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)], now_ts=now)
        locked_item = next(i for i in scan["items"] if Path(i["path"]) == locked_file)

        # Open an exclusive Windows handle simulating an active app lock
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        handle = k32.CreateFileW(str(locked_file), 0xC0000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        try:
            self.assertTrue(is_file_in_use(locked_file))
            res = delete_cleaner_items(
                item_ids=[locked_item["id"]],
                scanned_items=scan["items"],
                trash_fn=self.sandbox.move_to_mock_bin,
                log_path=self.sandbox.log_path,
                now_ts=now,
            )
            self.assertEqual(res["deleted_count"], 0)
            self.assertEqual(res["skipped_in_use"], 1)
            self.assertTrue(locked_file.exists())
        finally:
            k32.CloseHandle(handle)

        log_lines = read_cleaner_log(log_path=self.sandbox.log_path)
        self.assertTrue(any("SKIPPED_IN_USE" in line for line in log_lines))

    def test_mocked_move_to_bin_flow_and_no_empty_bin_api(self) -> None:
        tmp_db = self.sandbox_root / "u.db"
        telemetry = TelemetrySampler(10)
        usage = UsageTracker(db_path=tmp_db, seed_boot_uptime=False)
        try:
            api = LaptopManagerAPI(
                telemetry=telemetry,
                usage_tracker=usage,
                on_minimize=lambda: None,
                on_hide_to_tray=lambda: None,
                sandbox_cleaner=self.sandbox,
            )

            self.assertFalse(hasattr(api, "empty_recycle_bin"))
            self.assertFalse(hasattr(api, "get_recycle_bin"))
            self.assertFalse(hasattr(cleaner_mod, "empty_recycle_bin"))
            self.assertFalse(hasattr(cleaner_mod, "_default_empty_recycle_bin"))

            scan_view = api.scan_cleaner()
            self.assertTrue(scan_view["sandbox_mode"])
            self.assertEqual(scan_view["total_files"], 4)

            first_id = scan_view["items"][0]["id"]  # Chrome Cache item (not recent Temp)
            del_res = api.delete_selected([first_id])
            self.assertEqual(del_res["deleted_count"], 1)
            self.assertEqual(del_res["cleaner"]["total_files"], 3)
            self.assertEqual(self.sandbox.list_bin()["recycle_bin_count"], 1)

            log_res = api.get_cleaner_log()
            self.assertTrue(any("MOVED_TO_BIN" in l for l in log_res["lines"]))
        finally:
            telemetry.stop()
            usage.stop()


if __name__ == "__main__":
    unittest.main()
