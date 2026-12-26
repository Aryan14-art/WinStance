"""Configuration, resource paths, and local settings persistence."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

APP_NAME = "WinStance"
LEGACY_APP_NAME = "LaptopManager"
APP_TITLE = "WinStance"
APP_VERSION = "v1.0.0"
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


def load_settings() -> dict[str, Any]:
    """Load settings from disk, falling back cleanly to defaults."""
    settings = default_settings()
    try:
        path = get_settings_path(create=False)
        if not path.exists():
            return settings
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in settings:
                if key in raw:
                    settings[key] = raw[key]
    except (OSError, json.JSONDecodeError):
        pass
    return settings


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    """Merge updates into settings and persist them locally."""
    settings = load_settings()
    settings.update(updates)
    path = get_settings_path()
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    tmp_path.replace(path)
    return settings
