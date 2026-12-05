"""Entry point for ASUS TUF Laptop Manager."""

from __future__ import annotations

import argparse
import threading
from typing import Optional

from PIL import Image
import pystray
import webview

from backend.api import LaptopManagerAPI
from backend.cleaner import SandboxCleanerBackend
from backend.config import (
    APP_TITLE,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    MIN_HEIGHT,
    MIN_WIDTH,
    get_resource_dir,
    load_settings,
    save_settings,
)
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker
from backend.win32_helpers import (
    SingleInstanceGuard,
    apply_windows11_style,
    clamp_window_position,
    find_app_hwnd,
    focus_hwnd,
)


class AppRuntime:
    """Coordinates window lifecycle, position persistence, tray icon, and single-instance wakeups."""

    def __init__(
        self,
        start_minimized: bool,
        guard: SingleInstanceGuard,
        telemetry: TelemetrySampler,
        usage_tracker: UsageTracker,
    ) -> None:
        self.start_minimized = start_minimized
        self.guard = guard
        self.telemetry = telemetry
        self.usage_tracker = usage_tracker
        self.window: Optional[webview.Window] = None
        self.hwnd: Optional[int] = None
        self.tray: Optional[pystray.Icon] = None
        self.quitting = False
        self._stop_event = threading.Event()
        self._save_timer: Optional[threading.Timer] = None
        self._save_lock = threading.Lock()

    def _ensure_hwnd(self) -> Optional[int]:
        if not self.hwnd:
            self.hwnd = find_app_hwnd(APP_TITLE)
        return self.hwnd

    def persist_window_bounds(self) -> None:
        """Save current window position and dimensions after a short debounce."""
        if not self.window or self.quitting:
            return
        try:
            x = int(self.window.x)
            y = int(self.window.y)
            w = max(MIN_WIDTH, int(self.window.width))
            h = max(MIN_HEIGHT, int(self.window.height))
        except Exception:
            return

        # Ignore off-screen minimized coordinates
        if x <= -30000 or y <= -30000:
            return

        x, y = clamp_window_position(x, y, w, h)
        save_settings(
            {
                "window_x": x,
                "window_y": y,
                "window_width": w,
                "window_height": h,
            }
        )

    def schedule_bounds_save(self, *_args: object) -> None:
        """Debounce move/resize events before writing settings.json."""
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(0.35, self.persist_window_bounds)
            self._save_timer.daemon = True
            self._save_timer.start()

    def minimize_window(self) -> None:
        if self.window:
            self.window.minimize()

    def hide_to_tray(self) -> None:
        self.persist_window_bounds()
        if self.window:
            self.window.hide()

    def show_window(self) -> None:
        if not self.window:
            return
        self.window.show()
        self.window.restore()
        hwnd = self._ensure_hwnd()
        apply_windows11_style(hwnd)
        focus_hwnd(hwnd)

    def quit_app(self) -> None:
        """Persist state, stop background tray/watchers, and close the window."""
        self.persist_window_bounds()
        self.quitting = True
        self._stop_event.set()
        self.telemetry.stop()
        self.usage_tracker.stop()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        if self.window:
            try:
                self.window.destroy()
            except Exception:
                pass

    def on_closing(self) -> bool:
        """Intercept window close button / Alt+F4 to keep running in the system tray."""
        if self.quitting:
            return True
        self.hide_to_tray()
        return False

    def on_shown(self) -> None:
        """Apply Windows 11 DWM rounded corners and dark glass styling once visible."""
        hwnd = self._ensure_hwnd()
        apply_windows11_style(hwnd)

    def _start_tray(self) -> None:
        icon_path = get_resource_dir() / "assets" / "app.ico"
        tray_image = Image.open(icon_path)
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda _icon, _item: self.show_window(), default=True),
            pystray.MenuItem("Quit", lambda _icon, _item: self.quit_app()),
        )
        self.tray = pystray.Icon("tuf_laptop_manager", tray_image, APP_TITLE, menu)
        self.tray.run()

    def _watch_show_signals(self) -> None:
        while not self._stop_event.is_set():
            if self.guard.wait_for_show_signal(500):
                self.show_window()

    def on_webview_ready(self) -> None:
        """Start tray icon and single-instance wakeup listener once pywebview is ready."""
        if not self.start_minimized:
            self.on_shown()

        tray_thread = threading.Thread(target=self._start_tray, daemon=True, name="TrayThread")
        tray_thread.start()

        signal_thread = threading.Thread(
            target=self._watch_show_signals, daemon=True, name="SingleInstanceWatcher"
        )
        signal_thread.start()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ASUS TUF Laptop Manager")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start hidden in the system tray.",
    )
    parser.add_argument(
        "--sandbox-cleaner",
        action="store_true",
        help="Use isolated dummy folders and a mocked Recycle Bin for safe cleaner testing.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    guard = SingleInstanceGuard()
    if guard.already_running:
        guard.signal_existing()
        guard.release()
        return

    settings = load_settings()
    width = max(MIN_WIDTH, int(settings.get("window_width") or DEFAULT_WIDTH))
    height = max(MIN_HEIGHT, int(settings.get("window_height") or DEFAULT_HEIGHT))
    raw_x = settings.get("window_x")
    raw_y = settings.get("window_y")

    x: Optional[int] = None
    y: Optional[int] = None
    if isinstance(raw_x, (int, float)) and isinstance(raw_y, (int, float)):
        x, y = clamp_window_position(int(raw_x), int(raw_y), width, height)

    telemetry = TelemetrySampler(history_seconds=60)
    telemetry.start()
    usage_tracker = UsageTracker()
    usage_tracker.start()

    res_dir = get_resource_dir()
    sandbox_cleaner = (
        SandboxCleanerBackend(res_dir / "test_sandbox") if args.sandbox_cleaner else None
    )

    runtime = AppRuntime(
        start_minimized=args.minimized,
        guard=guard,
        telemetry=telemetry,
        usage_tracker=usage_tracker,
    )
    api = LaptopManagerAPI(
        telemetry=telemetry,
        usage_tracker=usage_tracker,
        on_minimize=runtime.minimize_window,
        on_hide_to_tray=runtime.hide_to_tray,
        sandbox_cleaner=sandbox_cleaner,
    )

    ui_url = (res_dir / "ui" / "index.html").as_uri()
    icon_path = str(res_dir / "assets" / "app.ico")

    window = webview.create_window(
        title=APP_TITLE,
        url=ui_url,
        js_api=api,
        width=width,
        height=height,
        x=x,
        y=y,
        resizable=True,
        min_size=(MIN_WIDTH, MIN_HEIGHT),
        hidden=args.minimized,
        frameless=True,
        easy_drag=False,
        shadow=True,
        on_top=False,
        background_color="#0B1018",
    )
    runtime.window = window
    window.events.closing += runtime.on_closing
    window.events.shown += runtime.on_shown
    window.events.moved += runtime.schedule_bounds_save
    window.events.resized += runtime.schedule_bounds_save

    try:
        webview.start(func=runtime.on_webview_ready, icon=icon_path, debug=False)
    finally:
        runtime.quitting = True
        runtime._stop_event.set()
        telemetry.stop()
        usage_tracker.stop()
        guard.release()


if __name__ == "__main__":
    main()
