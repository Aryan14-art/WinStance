"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from typing import Any, Callable, Optional

from backend.cleaner import (
    DEFAULT_PAGE_SIZE,
    detect_running_browsers,
    list_recycle_bin,
    paginate_items,
    scan_cleaner as run_cleaner_scan,
)
from backend.config import save_settings
from backend.sample_data import get_stage1_dashboard
from backend.startup import is_startup_enabled, set_startup_enabled
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class LaptopManagerAPI:
    """Methods callable from window.pywebview.api in JavaScript."""

    def __init__(
        self,
        telemetry: TelemetrySampler,
        usage_tracker: UsageTracker,
        on_minimize: Callable[[], None],
        on_hide_to_tray: Callable[[], None],
    ) -> None:
        self._telemetry = telemetry
        self._usage = usage_tracker
        self._on_minimize = on_minimize
        self._on_hide_to_tray = on_hide_to_tray
        self._last_cleaner_full: Optional[dict[str, Any]] = None

    def _build_cleaner_view(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        if self._last_cleaner_full is None:
            bin_info = list_recycle_bin()
            return {
                "mode": "Stage 4 · Scan Only (Deletion disabled)",
                "deletion_enabled": False,
                "scanned": False,
                "running_browsers": detect_running_browsers(),
                "items": [],
                "page": 1,
                "page_size": page_size,
                "total_pages": 1,
                "total_matching": 0,
                "total_matching_bytes": 0,
                "total_files": 0,
                "total_bytes": 0,
                "category_totals": [],
                "scanned_folders": [],
                "skipped_reparse": 0,
                "skipped_inaccessible": 0,
                **bin_info,
            }

        full = self._last_cleaner_full
        paged = paginate_items(
            full["items"],
            page=page,
            page_size=page_size,
            category=category,
            older_than_24h=older_than_24h,
        )
        return {
            "mode": full["mode"],
            "deletion_enabled": False,
            "scanned": True,
            "running_browsers": full["running_browsers"],
            "category_totals": full["category_totals"],
            "scanned_folders": full["scanned_folders"],
            "total_files": full["total_files"],
            "total_bytes": full["total_bytes"],
            "skipped_reparse": full["skipped_reparse"],
            "skipped_inaccessible": full["skipped_inaccessible"],
            "recycle_bin_count": full["recycle_bin_count"],
            "recycle_bin_size_bytes": full["recycle_bin_size_bytes"],
            "recycle_bin_size_mb": full["recycle_bin_size_mb"],
            "recycle_bin_items": full["recycle_bin_items"],
            "active_category": category,
            "older_than_24h": older_than_24h,
            **paged,
        }

    def get_dashboard_state(self) -> dict[str, Any]:
        """Return live telemetry, live usage/screen time, and current Stage 4 cleaner state."""
        data = get_stage1_dashboard()
        live = self._telemetry.get_snapshot()
        usage = self._usage.get_usage_snapshot()

        data["stage"] = "Stage 4 · Cleaner Scan"
        if live:
            data["device"] = live["device"]
            data["overview"] = {
                **live["overview"],
                "screen_time_today_sec": usage["screen_time_today_sec"],
                "screen_time_today_min": usage["screen_time_today_min"],
            }
            data["performance"] = live["performance"]
            data["storage"] = live["storage"]

        data["usage"] = usage
        data["cleaner"] = self._build_cleaner_view()
        data["settings"] = {
            "start_with_windows": is_startup_enabled(),
            "startup_wired": True,
        }
        return data

    def scan_cleaner(self, page_size: int = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
        """Run a read-only Stage 4 scan and return page 1 (deletion remains disabled)."""
        self._last_cleaner_full = run_cleaner_scan()
        return self._build_cleaner_view(page=1, page_size=page_size, category="All", older_than_24h=False)

    def get_cleaner_page(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        """Return a specific filtered page of the latest Stage 4 scan."""
        return self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            older_than_24h=bool(older_than_24h),
        )

    def get_recycle_bin(self) -> dict[str, Any]:
        """Return current Recycle Bin items read-only."""
        bin_info = list_recycle_bin()
        if self._last_cleaner_full is not None:
            self._last_cleaner_full.update(bin_info)
        return bin_info

    def delete_selected(self, *_args: object, **_kwargs: object) -> dict[str, Any]:
        """Disabled in Stage 4 (scan-only)."""
        return {
            "ok": False,
            "disabled": True,
            "error": "Move to Bin is disabled in Stage 4 (scan-only).",
        }

    def empty_recycle_bin(self, *_args: object, **_kwargs: object) -> dict[str, Any]:
        """Disabled in Stage 4 (scan-only)."""
        return {
            "ok": False,
            "disabled": True,
            "error": "Emptying the Recycle Bin is disabled in Stage 4 (scan-only).",
        }

    def minimize_window(self) -> None:
        """Minimize the main application window."""
        self._on_minimize()

    def close_to_tray(self) -> None:
        """Hide the main window to the system tray without stopping background tracking."""
        self._on_hide_to_tray()

    def set_start_with_windows(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable HKCU Run startup registration and persist locally."""
        actual, note = set_startup_enabled(bool(enabled))
        save_settings({"start_with_windows": actual})
        return {
            "ok": actual == bool(enabled),
            "start_with_windows": actual,
            "note": note,
        }
