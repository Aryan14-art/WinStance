"""Unit tests for Stage 5 cleaner deletion, tested strictly on dummy folders & mocked bin."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import tempfile
import unittest

from backend.api import LaptopManagerAPI
from backend.cleaner import (
    SandboxCleanerBackend,
    ScanTarget,
    delete_cleaner_items,
    empty_recycle_bin,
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
        locked_file = self.sandbox.temp_dir / "locked_in_use.tmp"
        locked_file.write_bytes(b"locked" * 50)

        scan = scan_targets([ScanTarget("User Temp", self.sandbox.temp_dir)])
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
            )
            self.assertEqual(res["deleted_count"], 0)
            self.assertEqual(res["skipped_in_use"], 1)
            self.assertTrue(locked_file.exists())
        finally:
            k32.CloseHandle(handle)

        log_lines = read_cleaner_log(log_path=self.sandbox.log_path)
        self.assertTrue(any("SKIPPED_IN_USE" in line for line in log_lines))

    def test_empty_mocked_recycle_bin_and_api_flow(self) -> None:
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

            scan_view = api.scan_cleaner()
            self.assertTrue(scan_view["sandbox_mode"])
            self.assertEqual(scan_view["total_files"], 4)
            self.assertEqual(scan_view["recycle_bin_count"], 0)

            first_id = scan_view["items"][0]["id"]
            del_res = api.delete_selected([first_id])
            self.assertEqual(del_res["deleted_count"], 1)
            self.assertEqual(del_res["cleaner"]["total_files"], 3)
            self.assertEqual(del_res["cleaner"]["recycle_bin_count"], 1)

            empty_res = api.empty_recycle_bin()
            self.assertTrue(empty_res["ok"])
            self.assertEqual(empty_res["emptied_count"], 1)
            self.assertEqual(empty_res["recycle_bin_count"], 0)
            self.assertEqual(empty_res["cleaner"]["recycle_bin_count"], 0)

            log_res = api.get_cleaner_log()
            self.assertTrue(any("EMPTY_BIN_PERMANENT" in l for l in log_res["lines"]))
        finally:
            telemetry.stop()
            usage.stop()

    def test_empty_recycle_bin_when_already_empty(self) -> None:
        res = empty_recycle_bin(
            empty_fn=self.sandbox.empty_mock_bin,
            bin_reader=self.sandbox.list_bin,
            log_path=self.sandbox.log_path,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["emptied_count"], 0)


if __name__ == "__main__":
    unittest.main()
