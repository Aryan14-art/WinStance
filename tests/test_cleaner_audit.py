"""Security & read-only audit tests for Storage Advisor (sandbox files & mocks only)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.api import LaptopManagerAPI
from backend.cleaner import SandboxCleanerBackend
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class StorageAdvisorAuditTests(unittest.TestCase):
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

    def test_sandbox_mode_is_completely_read_only_and_never_touches_real_windows(self) -> None:
        tmp_db = self.sandbox_root / "audit_usage.db"
        telemetry = TelemetrySampler(10)
        usage = UsageTracker(db_path=tmp_db, seed_boot_uptime=False)
        try:
            with (
                patch("backend.cleaner.scan_installed_programs", side_effect=AssertionError("real registry read called")),
                patch("backend.cleaner.query_recycle_bin_summary", side_effect=AssertionError("real recycle bin queried")),
                patch("backend.cleaner.subprocess.Popen", side_effect=AssertionError("real Explorer spawned")),
                patch("backend.cleaner.os.startfile", side_effect=AssertionError("real shell startfile spawned"), create=True),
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
                self.assertEqual(dash["cleaner"]["recycle_bin"]["recycle_bin_count"], 4)

                scan_view = api.scan_cleaner()
                self.assertTrue(scan_view["scanned"])
                self.assertGreaterEqual(scan_view["summary"]["total_items"], 5)

                # Snapshot every seeded file before actions
                seeded_files = [
                    p
                    for p in self.sandbox_root.rglob("*")
                    if p.is_file() and p.name != "cleaner_sandbox.log" and "audit_usage.db" not in p.name
                ]
                self.assertGreaterEqual(len(seeded_files), 5)

                # Simulate Open in Explorer + Windows shortcuts cleanly in sandbox
                exp_target = next(
                    it["explorer_target"] for it in scan_view["items"] if it["explorer_target"]
                )
                exp_res = api.open_in_explorer(exp_target)
                self.assertTrue(exp_res["ok"])
                self.assertTrue(exp_res["sandbox_simulated"])

                for shortcut in ("apps", "storage", "recycle_bin"):
                    sc_res = api.open_windows_settings(shortcut)
                    self.assertTrue(sc_res["ok"])
                    self.assertTrue(sc_res["sandbox_simulated"])

                # Confirm zero files were modified, moved, or deleted anywhere
                for f in seeded_files:
                    self.assertTrue(f.exists(), f"Advisor must never delete {f}")
                self.assertTrue(self.outside_file.exists())
                self.assertEqual(self.outside_file.read_text(encoding="utf-8"), "important user file")
        finally:
            telemetry.stop()
            usage.stop()


if __name__ == "__main__":
    unittest.main()
