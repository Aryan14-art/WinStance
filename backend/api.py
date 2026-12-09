"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any, Callable, Optional

from backend.cleaner import (
    CLEANER_BATCH_SIZE,
    DEFAULT_PAGE_SIZE,
    SandboxCleanerBackend,
    build_default_scan_targets,
    check_recycle_bin_batch_capacity,
    delete_cleaner_items,
    delete_cleaner_items_batched,
    detect_running_browsers,
    detect_running_installers,
    filter_cleaner_items,
    get_cleaner_log_path,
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
        self._batch_lock = threading.Lock()
        self._batch_job: Optional[dict[str, Any]] = None
        self._batch_cancel_event: Optional[threading.Event] = None

    def _build_cleaner_view(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        if self._last_cleaner_full is None:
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
                "running_installers": [] if self._sandbox_cleaner else detect_running_installers(),
                "items": [],
                "page": 1,
                "page_size": page_size,
                "total_pages": 1,
                "total_matching": 0,
                "total_matching_bytes": 0,
                "eligible_matching_count": 0,
                "eligible_matching_bytes": 0,
                "protected_matching_count": 0,
                "total_files": 0,
                "total_bytes": 0,
                "eligible_total": 0,
                "protected_recent_total": 0,
                "category_totals": [],
                "scanned_folders": [],
                "skipped_reparse": 0,
                "skipped_inaccessible": 0,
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
            "running_installers": full.get("running_installers", []),
            "category_totals": full["category_totals"],
            "scanned_folders": full["scanned_folders"],
            "total_files": full["total_files"],
            "total_bytes": full["total_bytes"],
            "eligible_total": full.get("eligible_total", full["total_files"]),
            "protected_recent_total": full.get("protected_recent_total", 0),
            "skipped_reparse": full["skipped_reparse"],
            "skipped_inaccessible": full["skipped_inaccessible"],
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

    def _apply_deleted_ids(self, deleted_set: set[str]) -> None:
        if not deleted_set or self._last_cleaner_full is None:
            return
        remaining = [
            it for it in self._last_cleaner_full["items"] if it["id"] not in deleted_set
        ]
        cat_map: dict[str, dict[str, Any]] = {}
        total_bytes = 0
        eligible_total = 0
        protected_total = 0
        for it in remaining:
            total_bytes += it["size_bytes"]
            if it.get("temp_protected_recent"):
                protected_total += 1
            else:
                eligible_total += 1
            ce = cat_map.setdefault(
                it["category"], {"category": it["category"], "count": 0, "bytes": 0}
            )
            ce["count"] += 1
            ce["bytes"] += it["size_bytes"]
        cat_list = sorted(cat_map.values(), key=lambda c: c["bytes"], reverse=True)
        self._last_cleaner_full["items"] = remaining
        self._last_cleaner_full["total_files"] = len(remaining)
        self._last_cleaner_full["total_bytes"] = total_bytes
        self._last_cleaner_full["eligible_total"] = eligible_total
        self._last_cleaner_full["protected_recent_total"] = protected_total
        self._last_cleaner_full["category_totals"] = [
            {"category": "All", "count": len(remaining), "bytes": total_bytes},
            *cat_list,
        ]

    def select_cleaner_view(
        self, category: str = "All", older_than_24h: bool = False
    ) -> dict[str, Any]:
        """Return all eligible item IDs/metadata matching the active filter and category."""
        if self._last_cleaner_full is None:
            return {"ok": False, "count": 0, "bytes": 0, "items": []}
        filtered = filter_cleaner_items(
            self._last_cleaner_full["items"],
            category=category,
            older_than_24h=bool(older_than_24h),
        )
        eligible = [it for it in filtered if not it.get("temp_protected_recent")]
        light = [
            {"id": it["id"], "category": it["category"], "size_bytes": it["size_bytes"]}
            for it in eligible
        ]
        return {
            "ok": True,
            "count": len(light),
            "bytes": sum(x["size_bytes"] for x in light),
            "items": light,
        }

    def start_delete_selected(
        self,
        item_ids: list[str],
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        """Check Recycle Bin capacity, then execute batched Move to Bin asynchronously."""
        if self._last_cleaner_full is None:
            return {"ok": False, "error": "Please scan before deleting files."}
        ordered_ids = list(dict.fromkeys(item_ids or []))
        if not ordered_ids:
            return {"ok": False, "error": "No files were selected."}

        with self._batch_lock:
            if self._batch_job is not None and not self._batch_job.get("done"):
                return {"ok": False, "error": "A Move to Bin job is already running."}

        scanned = self._last_cleaner_full["items"]
        by_id = {it["id"]: it for it in scanned}
        selected_objs = [by_id[iid] for iid in ordered_ids if iid in by_id]
        if self._sandbox_cleaner is None:
            cap_ok, cap_err, _ = check_recycle_bin_batch_capacity(selected_objs)
            if not cap_ok:
                return {"ok": False, "blocked_by_capacity": True, "error": cap_err}

        trash_fn = self._sandbox_cleaner.move_to_mock_bin if self._sandbox_cleaner else None
        log_path = self._sandbox_cleaner.log_path if self._sandbox_cleaner else None
        allowed_roots = (
            [self._sandbox_cleaner.temp_dir, self._sandbox_cleaner.cache_dir]
            if self._sandbox_cleaner is not None
            else [t.path for t in build_default_scan_targets()]
        )

        cancel_ev = threading.Event()
        total_batches = max(1, (len(ordered_ids) + CLEANER_BATCH_SIZE - 1) // CLEANER_BATCH_SIZE)
        with self._batch_lock:
            self._batch_cancel_event = cancel_ev
            self._batch_job = {
                "done": False,
                "processed": 0,
                "total": len(ordered_ids),
                "pct": 0.0,
                "current_batch": 1,
                "total_batches": total_batches,
                "moved_count": 0,
                "moved_bytes": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "result": None,
            }

        def on_prog(p: dict[str, Any]) -> None:
            with self._batch_lock:
                if self._batch_job is not None:
                    self._batch_job.update(p)

        def worker() -> None:
            res = delete_cleaner_items_batched(
                item_ids=ordered_ids,
                scanned_items=scanned,
                batch_size=CLEANER_BATCH_SIZE,
                trash_fn=trash_fn,
                log_path=log_path,
                allowed_roots=allowed_roots,
                cancel_event=cancel_ev,
                progress_cb=on_prog,
                check_capacity=(self._sandbox_cleaner is None),
            )
            self._apply_deleted_ids(set(res.get("deleted_ids", [])))
            with self._batch_lock:
                if self._batch_job is not None:
                    self._batch_job.update(
                        {
                            "done": True,
                            "processed": res.get("selected_total", len(ordered_ids)) - res.get("cancelled_remaining", 0),
                            "pct": 100.0 if not res.get("cancelled") else self._batch_job.get("pct", 0.0),
                            "moved_count": res.get("moved_count", 0),
                            "moved_bytes": res.get("moved_bytes", 0),
                            "skipped_count": res.get("skipped_count", 0),
                            "failed_count": res.get("failed_count", 0),
                            "result": res,
                        }
                    )

        threading.Thread(target=worker, daemon=True, name="CleanerBatchWorker").start()
        return {"ok": True, "total": len(ordered_ids), "total_batches": total_batches}

    def get_delete_progress(
        self,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        category: str = "All",
        older_than_24h: bool = False,
    ) -> dict[str, Any]:
        """Return live progress and final summary/page view for the active batch Move to Bin job."""
        with self._batch_lock:
            job = dict(self._batch_job) if self._batch_job is not None else None
        if job is None:
            return {"done": True, "result": None}
        if job.get("done") and job.get("result") is not None:
            res = dict(job["result"])
            res.pop("details", None)
            res["cleaner"] = self._build_cleaner_view(
                page=page,
                page_size=page_size,
                category=category,
                older_than_24h=bool(older_than_24h),
            )
            job["result"] = res
        return job

    def cancel_delete_job(self) -> dict[str, bool]:
        """Request immediate cancellation of the active batched Move to Bin job."""
        with self._batch_lock:
            if self._batch_cancel_event is not None:
                self._batch_cancel_event.set()
                return {"ok": True}
        return {"ok": False}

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
            else [t.path for t in build_default_scan_targets()]
        )

        res = delete_cleaner_items(
            item_ids=list(item_ids or []),
            scanned_items=self._last_cleaner_full["items"],
            trash_fn=trash_fn,
            log_path=log_path,
            allowed_roots=allowed_roots,
        )

        self._apply_deleted_ids(set(res.get("deleted_ids", [])))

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
