"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time
from typing import Any, Callable, Optional

from backend.cleaner import (
    DEFAULT_PAGE_SIZE,
    SandboxCleanerBackend,
    _resolve_known_user_folder,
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
    validate_custom_advisor_folder,
)
from backend.config import (
    APP_VERSION,
    VALID_IDLE_MINUTES,
    VALID_LARGE_FILE_MBS,
    VALID_THEMES,
    default_settings,
    load_settings,
    save_settings,
)
from backend.sample_data import get_stage1_dashboard
from backend.startup import is_startup_enabled, set_startup_enabled
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker


class WinStanceAPI:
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
        on_pick_folder: Optional[Callable[[], Optional[str]]] = None,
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
        self._on_pick_folder = on_pick_folder or (lambda: None)
        self._sandbox_cleaner = sandbox_cleaner
        self._last_cleaner_full: Optional[dict[str, Any]] = None
        self._last_prune_ts: float = 0.0
        self._initial_rbin: Optional[dict[str, Any]] = (
            {"recycle_bin_count": 4, "recycle_bin_size_bytes": 245 * 1024 * 1024, "recycle_bin_size_mb": 245.0}
            if sandbox_cleaner is not None
            else None
        )
        cfg = self._load_active_settings()
        self._dismissed_ids: set[str] = {str(x) for x in (cfg.get("ignored_advisor_ids") or []) if x}
        self._ignored_labels: dict[str, str] = {
            str(k): str(v) for k, v in (cfg.get("ignored_advisor_labels") or {}).items()
        }
        try:
            self._usage.set_idle_threshold_minutes(int(cfg.get("idle_threshold_min") or 5))
        except Exception:
            pass

    def _sandbox_settings_path(self) -> Optional[Path]:
        if self._sandbox_cleaner is None:
            return None
        return self._sandbox_cleaner.root / "sandbox_settings.json"

    def _load_active_settings(self) -> dict[str, Any]:
        sb_path = self._sandbox_settings_path()
        if sb_path is not None:
            base = default_settings()
            if sb_path.exists():
                try:
                    raw = json.loads(sb_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        for k in base:
                            if k in raw:
                                base[k] = raw[k]
                except (OSError, json.JSONDecodeError):
                    pass
            return base
        return load_settings()

    def _save_active_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        sb_path = self._sandbox_settings_path()
        if sb_path is not None:
            cur = self._load_active_settings()
            cur.update(updates)
            sb_path.write_text(json.dumps(cur, indent=2), encoding="utf-8")
            return cur
        return save_settings(updates)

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

        cfg = self._load_active_settings()
        data["stage"] = (
            f"{APP_VERSION} · Sandbox" if self._sandbox_cleaner is not None else APP_VERSION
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
            "theme": cfg.get("theme") if cfg.get("theme") in VALID_THEMES else "dark",
            "idle_threshold_min": int(cfg.get("idle_threshold_min") or 5),
            "advisor_large_file_mb": int(cfg.get("advisor_large_file_mb") or 50),
            "advisor_custom_folders": list(cfg.get("advisor_custom_folders") or []),
            "ignored_advisor_count": len(self._dismissed_ids),
            "ignored_advisor_items": [
                {"id": iid, "label": self._ignored_labels.get(iid, iid)}
                for iid in sorted(self._dismissed_ids)
            ],
        }
        return data

    def scan_cleaner(self, page_size: int = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
        """Run a read-only Storage Advisor scan across installers, large files, caches, apps, and custom folders."""
        cfg = self._load_active_settings()
        large_mb = int(cfg.get("advisor_large_file_mb") or 50)
        custom_folders = list(cfg.get("advisor_custom_folders") or [])
        if self._sandbox_cleaner is not None:
            self._last_cleaner_full = self._sandbox_cleaner.scan(
                large_file_min_bytes=large_mb * 1024 * 1024,
                custom_folders=custom_folders,
            )
        else:
            self._last_cleaner_full = run_storage_advisor_scan(
                large_file_min_bytes=large_mb * 1024 * 1024,
                archive_min_bytes=min(large_mb, 25) * 1024 * 1024,
                custom_folders=custom_folders,
            )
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
        """Hide one suggestion persistently across sessions and recalculate reclaimable totals."""
        if item_id:
            iid = str(item_id)
            self._dismissed_ids.add(iid)
            if self._last_cleaner_full:
                match = next((it for it in self._last_cleaner_full["items"] if it.get("id") == iid), None)
                if match:
                    self._ignored_labels[iid] = str(match.get("name") or match.get("path") or iid)
            self._save_active_settings(
                {
                    "ignored_advisor_ids": sorted(self._dismissed_ids),
                    "ignored_advisor_labels": self._ignored_labels,
                }
            )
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
        """Restore all persistently ignored suggestions."""
        self._dismissed_ids.clear()
        self._ignored_labels.clear()
        self._save_active_settings({"ignored_advisor_ids": [], "ignored_advisor_labels": {}})
        return self._build_cleaner_view(
            page=page,
            page_size=page_size,
            category=category,
            search=search,
            min_age_days=float(min_age_days or 0),
            min_size_mb=float(min_size_mb or 0),
            sort_by=sort_by or "size_desc",
        )

    def set_advisor_large_file_mb(self, min_mb: int) -> dict[str, Any]:
        """Persist large-file threshold (25/50/100/250 MB) and re-scan if already scanned."""
        val = int(min_mb) if int(min_mb) in VALID_LARGE_FILE_MBS else 50
        self._save_active_settings({"advisor_large_file_mb": val})
        cleaner = self.scan_cleaner() if self._last_cleaner_full is not None else self._build_cleaner_view()
        return {"ok": True, "advisor_large_file_mb": val, "cleaner": cleaner}

    def add_advisor_custom_folder(self, raw_path: str) -> dict[str, Any]:
        """Validate and save a user custom folder/drive for Storage Advisor scans."""
        ok, norm_path, err = validate_custom_advisor_folder(raw_path)
        if not ok or norm_path is None:
            return {"ok": False, "error": err or "Invalid folder."}
        cfg = self._load_active_settings()
        folders = list(cfg.get("advisor_custom_folders") or [])
        norm_str = str(norm_path)
        if all(f.lower() != norm_str.lower() for f in folders):
            folders.append(norm_str)
            self._save_active_settings({"advisor_custom_folders": folders})
        cleaner = self.scan_cleaner() if self._last_cleaner_full is not None else self._build_cleaner_view()
        return {"ok": True, "advisor_custom_folders": folders, "added": norm_str, "cleaner": cleaner}

    def remove_advisor_custom_folder(self, raw_path: str) -> dict[str, Any]:
        """Remove a custom folder from Storage Advisor scans."""
        target = str(raw_path or "").strip().lower()
        cfg = self._load_active_settings()
        folders = [f for f in (cfg.get("advisor_custom_folders") or []) if str(f).lower() != target]
        self._save_active_settings({"advisor_custom_folders": folders})
        cleaner = self.scan_cleaner() if self._last_cleaner_full is not None else self._build_cleaner_view()
        return {"ok": True, "advisor_custom_folders": folders, "cleaner": cleaner}

    def pick_advisor_custom_folder(self) -> dict[str, Any]:
        """Open native Windows folder picker dialog to add a custom scan folder."""
        if self._sandbox_cleaner is not None:
            return self.add_advisor_custom_folder(str(self._sandbox_cleaner.desktop_dir))
        chosen = self._on_pick_folder()
        if not chosen:
            return {"ok": False, "cancelled": True}
        return self.add_advisor_custom_folder(chosen)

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

    def set_theme(self, theme_name: str) -> dict[str, Any]:
        """Persist and return selected UI theme ('dark', 'light', or 'high_contrast')."""
        chosen = str(theme_name or "").strip().lower()
        if chosen not in VALID_THEMES:
            chosen = "dark"
        self._save_active_settings({"theme": chosen})
        return {"ok": True, "theme": chosen}

    def set_idle_threshold_min(self, minutes: int) -> dict[str, Any]:
        """Persist and apply configurable idle detection timeout (2, 5, 10, or 15 min)."""
        raw = int(minutes)
        chosen = raw if raw in VALID_IDLE_MINUTES else 5
        applied = self._usage.set_idle_threshold_minutes(chosen)
        self._save_active_settings({"idle_threshold_min": applied})
        return {"ok": True, "idle_threshold_min": applied}

    def export_usage_csv(self) -> dict[str, Any]:
        """Export recorded daily and per-app screen-time history to a local CSV file."""
        if self._sandbox_cleaner is not None:
            dest_dir = self._sandbox_cleaner.downloads_dir
        else:
            dest_dir = _resolve_known_user_folder("Downloads", Path.home())
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        out_path = dest_dir / f"WinStance_Usage_{stamp}.csv"
        return self._usage.export_usage_csv(out_path)

    def set_start_with_windows(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable HKCU Run startup registration and persist locally."""
        actual, note = set_startup_enabled(bool(enabled))
        self._save_active_settings({"start_with_windows": actual})
        return {
            "ok": actual == bool(enabled),
            "start_with_windows": actual,
            "note": note,
        }


LaptopManagerAPI = WinStanceAPI
