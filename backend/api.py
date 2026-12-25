"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Callable, Optional

from backend.cleaner import (
    DEFAULT_PAGE_SIZE,
    SandboxCleanerBackend,
    compute_advisor_summary,
    detect_running_browsers,
    detect_running_installers,
    get_cleaner_log_path,
    open_path_in_explorer,
    open_windows_settings as open_windows_shortcut,
    prune_missing_advisor_items,
    query_advisor_items,
    query_recycle_bin_summary,
    read_cleaner_log,
    run_storage_advisor_scan,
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
        self._dismissed_ids: set[str] = set()
        self._last_prune_ts: float = 0.0
        self._initial_rbin: Optional[dict[str, Any]] = (
            {"recycle_bin_count": 4, "recycle_bin_size_bytes": 245 * 1024 * 1024, "recycle_bin_size_mb": 245.0}
            if sandbox_cleaner is not None
            else None
        )

    def _build_cleaner_view(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        search: str = "",
        min_age_days: float = 0,
        min_size_mb: float = 0,
        sort_by: str = "size_desc",
    ) -> dict[str, Any]:
        if self._last_cleaner_full is None:
            mode = (
                "Storage Advisor · Sandbox Test Mode (Read-Only)"
                if self._sandbox_cleaner is not None
                else "Storage Advisor Ready (Read-Only)"
            )
            if self._initial_rbin is None and self._sandbox_cleaner is None:
                self._initial_rbin = query_recycle_bin_summary()
            rbin = self._initial_rbin or {
                "recycle_bin_count": 0,
                "recycle_bin_size_bytes": 0,
                "recycle_bin_size_mb": 0.0,
            }
            return {
                "mode": mode,
                "sandbox_mode": self._sandbox_cleaner is not None,
                "scanned": False,
                "scan_duration_ms": 0.0,
                "running_browsers": [] if self._sandbox_cleaner else detect_running_browsers(),
                "running_installers": [] if self._sandbox_cleaner else detect_running_installers(),
                "items": [],
                "page": 1,
                "page_size": page_size,
                "total_pages": 1,
                "total_matching": 0,
                "total_matching_bytes": 0,
                "dismissed_count": 0,
                "scanned_folders": [],
                "skipped_reparse": 0,
                "skipped_inaccessible": 0,
                "recycle_bin": rbin,
                "summary": compute_advisor_summary([], recycle_bin=rbin),
                "active_category": category,
                "search": search,
                "min_age_days": min_age_days,
                "min_size_mb": min_size_mb,
                "sort_by": sort_by,
            }

        full = self._last_cleaner_full
        now_m = time.monotonic()
        if now_m - self._last_prune_ts >= 1.5:
            prune_missing_advisor_items(
                full,
                deep_recount_caches=False,
                sandbox_mode=(self._sandbox_cleaner is not None),
            )
            self._last_prune_ts = now_m
        all_items = full["items"]
        active_items = [it for it in all_items if it.get("id") not in self._dismissed_ids]
        summary = compute_advisor_summary(
            active_items,
            recycle_bin=full.get("recycle_bin"),
            temp_promoted_bytes=full.get("temp_promoted_bytes", 0),
        )
        paged = query_advisor_items(
            all_items,
            category=category,
            search=search,
            min_age_days=min_age_days,
            min_size_mb=min_size_mb,
            sort_by=sort_by,
            dismissed_ids=self._dismissed_ids,
            page=page,
            page_size=page_size,
        )
        return {
            "mode": full["mode"],
            "sandbox_mode": self._sandbox_cleaner is not None,
            "scanned": True,
            "scan_duration_ms": full.get("scan_duration_ms", 0.0),
            "running_browsers": full["running_browsers"],
            "running_installers": full.get("running_installers", []),
            "scanned_folders": full["scanned_folders"],
            "skipped_reparse": full["skipped_reparse"],
            "skipped_inaccessible": full["skipped_inaccessible"],
            "recycle_bin": full.get("recycle_bin", {"recycle_bin_count": 0, "recycle_bin_size_bytes": 0, "recycle_bin_size_mb": 0.0}),
            "summary": summary,
            "active_category": category,
            "search": search,
            "min_age_days": min_age_days,
            "min_size_mb": min_size_mb,
            "sort_by": sort_by,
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
        """Run a read-only Storage Advisor scan across installers, large files, caches, apps, and Recycle Bin."""
        self._dismissed_ids.clear()
        if self._sandbox_cleaner is not None:
            self._last_cleaner_full = self._sandbox_cleaner.scan()
        else:
            self._last_cleaner_full = run_storage_advisor_scan()
        self._last_prune_ts = time.monotonic()
        return self._build_cleaner_view(page=1, page_size=page_size)

    def sync_cleaner_deleted(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        search: str = "",
        min_age_days: float = 0,
        min_size_mb: float = 0,
        sort_by: str = "size_desc",
        deep: bool = False,
    ) -> dict[str, Any]:
        """Remove deleted/emptied items from the last scan and return updated view."""
        removed_count = 0
        if self._last_cleaner_full is not None:
            removed_count = prune_missing_advisor_items(
                self._last_cleaner_full,
                deep_recount_caches=bool(deep),
                sandbox_mode=(self._sandbox_cleaner is not None),
            )
            self._last_prune_ts = time.monotonic()
        view = self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            search=search,
            min_age_days=float(min_age_days or 0),
            min_size_mb=float(min_size_mb or 0),
            sort_by=sort_by or "size_desc",
        )
        view["removed_count"] = removed_count
        return view

    def query_advisor_view(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        search: str = "",
        min_age_days: float = 0,
        min_size_mb: float = 0,
        sort_by: str = "size_desc",
    ) -> dict[str, Any]:
        """Return filtered, searched, sorted, and paginated advisor suggestions."""
        if self._last_cleaner_full is not None:
            prune_missing_advisor_items(
                self._last_cleaner_full,
                deep_recount_caches=False,
                sandbox_mode=(self._sandbox_cleaner is not None),
            )
            self._last_prune_ts = time.monotonic()
        return self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            search=search,
            min_age_days=float(min_age_days or 0),
            min_size_mb=float(min_size_mb or 0),
            sort_by=sort_by or "size_desc",
        )

    def dismiss_advisor_item(
        self,
        item_id: str,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        search: str = "",
        min_age_days: float = 0,
        min_size_mb: float = 0,
        sort_by: str = "size_desc",
    ) -> dict[str, Any]:
        """Hide one suggestion for this session and recalculate reclaimable totals."""
        if item_id:
            self._dismissed_ids.add(str(item_id))
        return self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            search=search,
            min_age_days=float(min_age_days or 0),
            min_size_mb=float(min_size_mb or 0),
            sort_by=sort_by or "size_desc",
        )

    def restore_dismissed_advisor_items(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        search: str = "",
        min_age_days: float = 0,
        min_size_mb: float = 0,
        sort_by: str = "size_desc",
    ) -> dict[str, Any]:
        """Restore all session-dismissed suggestions."""
        self._dismissed_ids.clear()
        return self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            search=search,
            min_age_days=float(min_age_days or 0),
            min_size_mb=float(min_size_mb or 0),
            sort_by=sort_by or "size_desc",
        )

    def open_in_explorer(self, target_path: str) -> dict[str, Any]:
        """Validate path and open File Explorer selecting that file or opening that folder."""
        log_path = self._sandbox_cleaner.log_path if self._sandbox_cleaner else None
        res = open_path_in_explorer(
            target_path,
            sandbox_mode=(self._sandbox_cleaner is not None),
            log_path=log_path,
        )
        if res.get("missing") and self._last_cleaner_full is not None:
            prune_missing_advisor_items(
                self._last_cleaner_full,
                deep_recount_caches=False,
                sandbox_mode=(self._sandbox_cleaner is not None),
            )
            self._last_prune_ts = time.monotonic()
        return res

    def open_windows_settings(self, target_key: str) -> dict[str, Any]:
        """Open Windows Apps & Features, Storage Sense, or Recycle Bin safely."""
        log_path = self._sandbox_cleaner.log_path if self._sandbox_cleaner else None
        return open_windows_shortcut(
            target_key,
            sandbox_mode=(self._sandbox_cleaner is not None),
            log_path=log_path,
        )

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
