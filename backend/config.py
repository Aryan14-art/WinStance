"""Configuration, resource paths, and local settings persistence."""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any, Callable

_SETTINGS_LOCK = threading.RLock()

APP_NAME = "WinStance"
LEGACY_APP_NAME = "LaptopManager"
APP_TITLE = "WinStance"
APP_VERSION = "v1.0.2"
DEFAULT_WIDTH = 780
DEFAULT_HEIGHT = 540
MIN_WIDTH = 480
MIN_HEIGHT = 480

VALID_THEMES = ("dark", "light", "high_contrast")
VALID_IDLE_MINUTES = (2, 5, 10, 15)
VALID_LARGE_FILE_MBS = (25, 50, 100, 250)


def get_resource_dir() -> Path:
    """Return the root directory containing bundled assets and UI files."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def _migrate_legacy_data_dir_once(legacy_dir: Path, new_dir: Path) -> None:
    """One-time safe copy from %LOCALAPPDATA%\\LaptopManager to %LOCALAPPDATA%\\WinStance if new DB absent."""
    try:
        if not legacy_dir.exists() or (new_dir / "usage.db").exists():
            return
        legacy_db = legacy_dir / "usage.db"
        if legacy_db.exists():
            dest_db = new_dir / "usage.db"
            # Use SQLite online backup so any legacy WAL frames are cleanly folded into dest_db
            src_conn = sqlite3.connect(str(legacy_db), timeout=5.0)
            try:
                dst_conn = sqlite3.connect(str(dest_db), timeout=5.0)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
        for fname in ("settings.json", "cleaner.log"):
            src_f = legacy_dir / fname
            dst_f = new_dir / fname
            if src_f.exists() and not dst_f.exists():
                shutil.copy2(str(src_f), str(dst_f))
    except Exception:
        pass


def get_data_dir(create: bool = True) -> Path:
    """Return local data directory (%LOCALAPPDATA%\\WinStance; env overrides for isolated tests)."""
    override = os.environ.get("WINSTANCE_DATA_DIR") or os.environ.get("LAPTOP_MANAGER_DATA_DIR")
    if override:
        data_dir = Path(override)
        if create:
            data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir

    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    data_dir = base / APP_NAME
    if create:
        data_dir.mkdir(parents=True, exist_ok=True)
        _migrate_legacy_data_dir_once(base / LEGACY_APP_NAME, data_dir)
    return data_dir


def get_settings_path(create: bool = True) -> Path:
    """Return path to the persisted settings JSON file."""
    return get_data_dir(create=create) / "settings.json"


def default_settings() -> dict[str, Any]:
    """Return default application settings."""
    return {
        "window_x": None,
        "window_y": None,
        "window_width": DEFAULT_WIDTH,
        "window_height": DEFAULT_HEIGHT,
        "start_with_windows": False,
        "theme": "dark",
        "idle_threshold_min": 5,
        "advisor_large_file_mb": 50,
        "ignored_advisor_ids": [],
        "ignored_advisor_labels": {},
        "advisor_custom_folders": [],
    }


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _coerce_optional_coord(val: Any, default: Any) -> Any:
    if val is None:
        return None
    return int(round(float(val))) if _is_finite_number(val) else default


def _coerce_dimension(val: Any, minimum: int, default: int) -> int:
    if not _is_finite_number(val):
        return default
    iv = int(round(float(val)))
    return iv if iv >= minimum else default


def _coerce_str_list(val: Any, default: list[str]) -> list[str]:
    if not isinstance(val, list):
        return list(default)
    return [item for item in val if isinstance(item, str)]


def _coerce_str_dict(val: Any, default: dict[str, str]) -> dict[str, str]:
    if not isinstance(val, dict):
        return dict(default)
    return {k: v for k, v in val.items() if isinstance(k, str) and isinstance(v, str)}


_SETTING_VALIDATORS: dict[str, Callable[[Any, Any], Any]] = {
    "window_x": _coerce_optional_coord,
    "window_y": _coerce_optional_coord,
    "window_width": lambda v, d: _coerce_dimension(v, MIN_WIDTH, d),
    "window_height": lambda v, d: _coerce_dimension(v, MIN_HEIGHT, d),
    "start_with_windows": lambda v, d: v if isinstance(v, bool) else d,
    "theme": lambda v, d: v if isinstance(v, str) and v in VALID_THEMES else d,
    "idle_threshold_min": lambda v, d: (
        v if isinstance(v, int) and not isinstance(v, bool) and v in VALID_IDLE_MINUTES else d
    ),
    "advisor_large_file_mb": lambda v, d: (
        v if isinstance(v, int) and not isinstance(v, bool) and v in VALID_LARGE_FILE_MBS else d
    ),
    "ignored_advisor_ids": _coerce_str_list,
    "ignored_advisor_labels": _coerce_str_dict,
    "advisor_custom_folders": _coerce_str_list,
}


def sanitize_settings(raw: Any) -> dict[str, Any]:
    """Return validated settings dictionary, falling back per-key to defaults on invalid values."""
    settings = default_settings()
    if not isinstance(raw, dict):
        return settings
    for key, default_val in settings.items():
        if key in raw:
            validator = _SETTING_VALIDATORS.get(key)
            settings[key] = validator(raw[key], default_val) if validator else raw[key]
    return settings


def load_settings() -> dict[str, Any]:
    """Load settings from disk, falling back cleanly to per-key defaults on corrupt bytes or bad types."""
    with _SETTINGS_LOCK:
        try:
            path = get_settings_path(create=False)
            if not path.exists():
                return default_settings()
            raw = json.loads(path.read_text(encoding="utf-8"))
            return sanitize_settings(raw)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return default_settings()


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    """Merge updates into settings and persist them locally."""
    with _SETTINGS_LOCK:
        settings = load_settings()
        if isinstance(updates, dict):
            settings.update(updates)
        settings = sanitize_settings(settings)
        path = get_settings_path()
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        tmp_path.replace(path)
        return settings
