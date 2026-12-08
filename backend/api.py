"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from backend.cleaner import (
    DEFAULT_PAGE_SIZE,
    SandboxCleanerBackend,
    delete_cleaner_items,
    detect_running_browsers,
    empty_recycle_bin as run_empty_recycle_bin,
    get_cleaner_log_path,
    list_recycle_bin,
    paginate_items,
    read_cleaner_log,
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
        on_toggle_maximize: Optional[Callable[[], bool]] = None,
        on_is_maximized: Optional[Callable[[], bool]] = None,
        on_start_drag: Optional[Callable[[], None]] = None,
        on_start_resize: Optional[Callable[[int], None]] = None,
        sandbox_cleaner: Optional[SandboxCleanerBackend] = None,
    ) -> None:
        self._telemetry = telemetry
        self._usage = usage_tracker
        self._on_minimize = on_minimize
        self._on_hide_to_tray = on_hide_to_tray
        self._on_toggle_maximize = on_toggle_maximize or (lambda: False)
        self._on_is_maximized = on_is_maximized or (lambda: False)
        self._on_start_drag = on_start_drag or (lambda: None)
        self._on_start_resize = on_start_resize or (lambda _ht: None)
        self._sandbox_cleaner = sandbox_cleaner
        self._last_cleaner_full: Optional[dict[str, Any]] = None

    def _current_bin_info(self) -> dict[str, Any]:
        if self._sandbox_cleaner is not None:
            return self._sandbox_cleaner.list_bin()
        return list_recycle_bin()

    def _build_cleaner_view(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        if self._last_cleaner_full is None:
            bin_info = self._current_bin_info()
            mode = (
                "Sandbox Test Mode (Dummy folders & mocked bin only)"
                if self._sandbox_cleaner is not None
                else "Safe Cleaner Ready"
            )
            return {
                "mode": mode,
                "deletion_enabled": True,
                "sandbox_mode": self._sandbox_cleaner is not None,
                "scanned": False,
                "running_browsers": [] if self._sandbox_cleaner else detect_running_browsers(),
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
            "deletion_enabled": True,
            "sandbox_mode": self._sandbox_cleaner is not None,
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
        """Return live telemetry, live usage/screen time, and current Stage 5 cleaner state."""
        data = get_stage1_dashboard()
        live = self._telemetry.get_snapshot()
        usage = self._usage.get_usage_snapshot()

        data["stage"] = (
            "v0.9.0 · Sandbox" if self._sandbox_cleaner is not None else "v0.9.0"
        )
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
        """Run a scan across User Temp, Browser Caches (or Sandbox) and Recycle Bin."""
        if self._sandbox_cleaner is not None:
            self._last_cleaner_full = self._sandbox_cleaner.scan()
        else:
            self._last_cleaner_full = run_cleaner_scan()
        return self._build_cleaner_view(page=1, page_size=page_size, category="All", older_than_24h=False)

    def get_cleaner_page(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        """Return a specific filtered page of the latest scan."""
        return self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            older_than_24h=bool(older_than_24h),
        )

    def get_recycle_bin(self) -> dict[str, Any]:
        """Return current Recycle Bin items read-only."""
        bin_info = self._current_bin_info()
        if self._last_cleaner_full is not None:
            self._last_cleaner_full.update(bin_info)
        return bin_info

    def delete_selected(
        self,
        item_ids: list[str],
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        """Move only ticked scanned items to Recycle Bin (or mocked bin in sandbox mode)."""
        if self._last_cleaner_full is None:
            return {"ok": False, "error": "Please scan before deleting files."}

        trash_fn = self._sandbox_cleaner.move_to_mock_bin if self._sandbox_cleaner else None
        log_path = self._sandbox_cleaner.log_path if self._sandbox_cleaner else None
        allowed_roots = (
            [self._sandbox_cleaner.temp_dir, self._sandbox_cleaner.cache_dir]
            if self._sandbox_cleaner is not None
            else [Path(f["path"]) for f in self._last_cleaner_full.get("scanned_folders", [])]
        )

        res = delete_cleaner_items(
            item_ids=list(item_ids or []),
            scanned_items=self._last_cleaner_full["items"],
            trash_fn=trash_fn,
            log_path=log_path,
            allowed_roots=allowed_roots,
        )

        deleted_set = set(res.get("deleted_ids", []))
        if deleted_set:
            remaining = [
                it for it in self._last_cleaner_full["items"] if it["id"] not in deleted_set
            ]
            cat_map: dict[str, dict[str, Any]] = {}
            total_bytes = 0
            for it in remaining:
                total_bytes += it["size_bytes"]
                ce = cat_map.setdefault(
                    it["category"], {"category": it["category"], "count": 0, "bytes": 0}
                )
                ce["count"] += 1
                ce["bytes"] += it["size_bytes"]
            cat_list = sorted(cat_map.values(), key=lambda c: c["bytes"], reverse=True)
            self._last_cleaner_full["items"] = remaining
            self._last_cleaner_full["total_files"] = len(remaining)
            self._last_cleaner_full["total_bytes"] = total_bytes
            self._last_cleaner_full["category_totals"] = [
                {"category": "All", "count": len(remaining), "bytes": total_bytes},
                *cat_list,
            ]

        bin_info = self._current_bin_info()
        self._last_cleaner_full.update(bin_info)

        res["cleaner"] = self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            older_than_24h=bool(older_than_24h),
        )
        return res

    def empty_recycle_bin(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        """Permanently empty the Recycle Bin (or mocked bin in sandbox mode) after confirmation."""
        empty_fn = self._sandbox_cleaner.empty_mock_bin if self._sandbox_cleaner else None
        bin_reader = self._sandbox_cleaner.list_bin if self._sandbox_cleaner else None
        log_path = self._sandbox_cleaner.log_path if self._sandbox_cleaner else None

        res = run_empty_recycle_bin(
            empty_fn=empty_fn,
            bin_reader=bin_reader,
            log_path=log_path,
        )
        if self._last_cleaner_full is not None:
            for k in (
                "recycle_bin_count",
                "recycle_bin_size_bytes",
                "recycle_bin_size_mb",
                "recycle_bin_items",
            ):
                if k in res:
                    self._last_cleaner_full[k] = res[k]

        res["cleaner"] = self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            older_than_24h=bool(older_than_24h),
        )
        return res

    def get_usage_day(self, date_str: str) -> dict[str, Any]:
        """Return Day view usage summary, 24-hour breakdown, and all recorded apps for a date."""
        return self._usage.get_day_view(date_str)

    def get_usage_week(self, week_offset: int = 0) -> dict[str, Any]:
        """Return calendar Week view usage bars, averages, top apps, and previous-week comparison."""
        return self._usage.get_week_view(week_offset=int(week_offset))

    def get_app_history(self, exe_name: str) -> dict[str, Any]:
        """Return per-day usage history for the specified application executable."""
        return self._usage.get_app_history(exe_name)

    def get_cleaner_log(self) -> dict[str, Any]:
        """Return recent lines from cleaner.log for inspection."""
        log_path = self._sandbox_cleaner.log_path if self._sandbox_cleaner else None
        return {
            "path": str(get_cleaner_log_path(log_path)),
            "lines": read_cleaner_log(limit=80, log_path=log_path),
        }

    def minimize_window(self) -> None:
        """Minimize the main application window."""
        self._on_minimize()

    def toggle_maximize(self) -> dict[str, bool]:
        """Toggle between compact/restored bounds and taskbar-safe maximised bounds."""
        return {"maximized": self._on_toggle_maximize()}

    def get_window_state(self) -> dict[str, bool]:
        """Return whether the window is currently maximised."""
        return {"maximized": self._on_is_maximized()}

    def start_drag(self) -> None:
        """Start native Win32 titlebar drag."""
        self._on_start_drag()

    def start_resize(self, hit_test_code: int) -> None:
        """Start native Win32 edge/corner resizing for the given HT* code (10..17)."""
        self._on_start_resize(int(hit_test_code))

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
