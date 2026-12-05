"""Configuration, resource paths, and local settings persistence."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

APP_NAME = "LaptopManager"
APP_TITLE = "TUF Laptop Manager"
DEFAULT_WIDTH = 780
DEFAULT_HEIGHT = 540
MIN_WIDTH = 720
MIN_HEIGHT = 500


def get_resource_dir() -> Path:
    """Return the root directory containing bundled assets and UI files."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """Return the local data directory (project data/ in dev, %LOCALAPPDATA%\\LaptopManager when frozen)."""
    override = os.environ.get("LAPTOP_MANAGER_DATA_DIR")
    if override:
        data_dir = Path(override)
    elif getattr(sys, "frozen", False):
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        data_dir = base / APP_NAME
    else:
        data_dir = Path(__file__).resolve().parent.parent / "data"

    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_settings_path() -> Path:
    """Return path to the persisted settings JSON file."""
    return get_data_dir() / "settings.json"


def default_settings() -> dict[str, Any]:
    """Return default application settings."""
    return {
        "window_x": None,
        "window_y": None,
        "window_width": DEFAULT_WIDTH,
        "window_height": DEFAULT_HEIGHT,
        "start_with_windows": False,
    }


def load_settings() -> dict[str, Any]:
    """Load settings from disk, falling back cleanly to defaults."""
    settings = default_settings()
    path = get_settings_path()
    if not path.exists():
        return settings
    try:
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
