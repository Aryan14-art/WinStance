"""JS-to-Python API bridge exposed to the pywebview frontend."""

from __future__ import annotations

from typing import Any, Callable

from backend.config import load_settings, save_settings
from backend.sample_data import get_stage1_dashboard
from backend.telemetry import TelemetrySampler


class LaptopManagerAPI:
    """Methods callable from window.pywebview.api in JavaScript."""

    def __init__(
        self,
        telemetry: TelemetrySampler,
        on_minimize: Callable[[], None],
        on_hide_to_tray: Callable[[], None],
    ) -> None:
        self._telemetry = telemetry
        self._on_minimize = on_minimize
        self._on_hide_to_tray = on_hide_to_tray

    def get_dashboard_state(self) -> dict[str, Any]:
        """Return live Stage 2 telemetry/storage plus Stage 3-5 sample placeholders."""
        data = get_stage1_dashboard()
        live = self._telemetry.get_snapshot()

        data["stage"] = "Stage 2 · Live Telemetry"
        if live:
            sample_screen_time = data["overview"]["screen_time_today_min"]
            data["device"] = live["device"]
            data["overview"] = {
                **live["overview"],
                "screen_time_today_min": sample_screen_time,
            }
            data["performance"] = live["performance"]
            data["storage"] = live["storage"]
            data["usage"]["live_uptime_min"] = live["overview"]["uptime_today_min"]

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
