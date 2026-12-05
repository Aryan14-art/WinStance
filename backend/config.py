"""Configuration, resource paths, and local settings persistence."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

APP_NAME = "LaptopManager"
APP_TITLE = "Laptop Manager"
DEFAULT_WIDTH = 780
DEFAULT_HEIGHT = 540
MIN_WIDTH = 440
MIN_HEIGHT = 440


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


def _find_legacy_source_data_dir(target_dir: Path) -> Optional[Path]:
    """Locate a sibling or repo-root source data/ directory when running frozen."""
    exe_dir = Path(sys.executable).resolve().parent
    for candidate in (exe_dir / "data", exe_dir.parent.parent / "data"):
        try:
            if (
                candidate.exists()
                and candidate.is_dir()
                and candidate.resolve() != target_dir.resolve()
                and any((candidate / name).exists() for name in ("usage.db", "settings.json", "cleaner.log"))
            ):
                return candidate
        except OSError:
            continue
    return None


def migrate_legacy_data_if_needed(
    target_dir: Optional[Path] = None,
    legacy_dir: Optional[Path] = None,
) -> bool:
    """One-time safe migration/merge from source data/ into the packaged %LOCALAPPDATA% store."""
    if target_dir is None:
        if os.environ.get("LAPTOP_MANAGER_DATA_DIR") or not getattr(sys, "frozen", False):
            return False
        target_dir = get_data_dir()

    target_dir.mkdir(parents=True, exist_ok=True)
    marker = target_dir / ".migrated_src_data.json"
    if marker.exists():
        return False

    src_dir = legacy_dir or _find_legacy_source_data_dir(target_dir)
    if src_dir is None or not src_dir.exists():
        return False

    migrated_items: list[str] = []

    src_settings = src_dir / "settings.json"
    dst_settings = target_dir / "settings.json"
    if src_settings.exists() and not dst_settings.exists():
        try:
            shutil.copy2(src_settings, dst_settings)
            migrated_items.append("settings.json")
        except OSError:
            pass

    src_log = src_dir / "cleaner.log"
    dst_log = target_dir / "cleaner.log"
    if src_log.exists() and not dst_log.exists():
        try:
            shutil.copy2(src_log, dst_log)
            migrated_items.append("cleaner.log")
        except OSError:
            pass

    src_db = src_dir / "usage.db"
    dst_db = target_dir / "usage.db"
    if src_db.exists():
        src_conn: Optional[sqlite3.Connection] = None
        dst_conn: Optional[sqlite3.Connection] = None
        try:
            src_conn = sqlite3.connect(str(src_db))
            dst_conn = sqlite3.connect(str(dst_db))
            with dst_conn:
                dst_conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_usage (
                        date TEXT PRIMARY KEY,
                        active_seconds REAL NOT NULL DEFAULT 0,
                        uptime_seconds REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                dst_conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS app_usage (
                        date TEXT NOT NULL,
                        exe_name TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        seconds REAL NOT NULL DEFAULT 0,
                        PRIMARY KEY (date, exe_name)
                    )
                    """
                )
                for day, active_sec, uptime_sec in src_conn.execute(
                    "SELECT date, active_seconds, uptime_seconds FROM daily_usage"
                ).fetchall():
                    dst_conn.execute(
                        """
                        INSERT INTO daily_usage (date, active_seconds, uptime_seconds)
                        VALUES (?, ?, ?)
                        ON CONFLICT(date) DO UPDATE SET
                            uptime_seconds = MAX(uptime_seconds, excluded.uptime_seconds),
                            active_seconds = MIN(
                                MAX(uptime_seconds, excluded.uptime_seconds),
                                active_seconds + excluded.active_seconds
                            )
                        """,
                        (day, float(active_sec or 0.0), float(uptime_sec or 0.0)),
                    )
                for day, exe_name, display_name, secs in src_conn.execute(
                    "SELECT date, exe_name, display_name, seconds FROM app_usage"
                ).fetchall():
                    dst_conn.execute(
                        """
                        INSERT INTO app_usage (date, exe_name, display_name, seconds)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(date, exe_name) DO UPDATE SET
                            seconds = seconds + excluded.seconds
                        """,
                        (day, str(exe_name), str(display_name), float(secs or 0.0)),
                    )
            migrated_items.append("usage.db")
        except (OSError, sqlite3.Error):
            pass
        finally:
            if src_conn is not None:
                try:
                    src_conn.close()
                except Exception:
                    pass
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass

    try:
        marker.write_text(
            json.dumps({"source": str(src_dir), "migrated": migrated_items}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    return bool(migrated_items)
