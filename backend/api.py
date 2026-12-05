"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from typing import Any, Callable

from backend.config import load_settings, save_settings
from backend.sample_data import get_stage1_dashboard


class LaptopManagerAPI:
    """Methods callable from window.pywebview.api in JavaScript."""

    def __init__(
        self,
        on_minimize: Callable[[], None],
        on_hide_to_tray: Callable[[], None],
    ) -> None:
        self._on_minimize = on_minimize
        self._on_hide_to_tray = on_hide_to_tray

    def get_dashboard_state(self) -> dict[str, Any]:
        """Return current settings and Stage 1 sample dashboard data."""
        data = get_stage1_dashboard()
        settings = load_settings()
        data["settings"] = {
            "start_with_windows": bool(settings.get("start_with_windows", False)),
            "startup_wired": False,
        }
        return data

    def minimize_window(self) -> None:
        """Minimize the main application window."""
        self._on_minimize()

    def close_to_tray(self) -> None:
        """Hide the main window to the system tray without stopping background tracking."""
        self._on_hide_to_tray()

    def set_start_with_windows(self, enabled: bool) -> dict[str, Any]:
        """Persist the 'Start with Windows' preference (Registry wiring added in Stage 3)."""
        updated = save_settings({"start_with_windows": bool(enabled)})
        return {
            "ok": True,
            "start_with_windows": bool(updated["start_with_windows"]),
            "note": "Preference saved locally. Windows login registration activates in Stage 3.",
        }
