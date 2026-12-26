"""Entry point for WinStance."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from typing import Optional

from PIL import Image
import pystray
import webview

from backend.api import WinStanceAPI
from backend.cleaner import SandboxCleanerBackend
from backend.config import (
    APP_TITLE,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    MIN_HEIGHT,
    MIN_WIDTH,
    get_data_dir,
    get_resource_dir,
    load_settings,
    save_settings,
)
from backend.startup import sync_startup_path_if_enabled
from backend.telemetry import TelemetrySampler
from backend.usage_tracker import UsageTracker
from backend.win32_helpers import (
    SingleInstanceGuard,
    apply_windows11_style,
    begin_invoke_ui,
    cancel_native_drag,
    clamp_window_position,
    enable_frameless_resize,
    find_app_hwnd,
    focus_hwnd,
    get_hwnd_scale,
    get_monitor_work_area_physical,
    get_window_bounds_logical,
    has_webview2_runtime,
    set_window_bounds_physical,
    show_fatal_error,
    start_native_drag,
    start_native_resize,
)


class AppRuntime:
    """Coordinates window lifecycle, position/size persistence, maximise/restore, and tray."""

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
        self.is_maximized = False
        self._restore_bounds: Optional[tuple[int, int, int, int]] = None
        self._programmatic_move_until = 0.0
        self._frameless_hooked = False
        self._ui_paused = bool(start_minimized)
        self._stop_event = threading.Event()
        self._save_timer: Optional[threading.Timer] = None
        self._save_lock = threading.Lock()

    def _ensure_hwnd(self) -> Optional[int]:
        if not self.hwnd:
            self.hwnd = find_app_hwnd(APP_TITLE)
        return self.hwnd

    def _current_logical_bounds(self) -> Optional[tuple[int, int, int, int]]:
        hwnd = self._ensure_hwnd()
        bounds = get_window_bounds_logical(hwnd)
        if bounds:
            return bounds
        if not self.window:
            return None
        try:
            return (
                int(self.window.x),
                int(self.window.y),
                max(MIN_WIDTH, int(self.window.width)),
                max(MIN_HEIGHT, int(self.window.height)),
            )
        except Exception:
            return None

    def persist_window_bounds(self) -> None:
        """Save current non-maximised window position and size."""
        if not self.window or self.quitting or self.is_maximized:
            return
        bounds = self._current_logical_bounds()
        if not bounds:
            return
        x, y, w, h = bounds
        if x <= -30000 or y <= -30000:
            return
        w = max(MIN_WIDTH, w)
        h = max(MIN_HEIGHT, h)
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
        if self.is_maximized and time.monotonic() > self._programmatic_move_until:
            # User manually dragged or resized out of maximised bounds
            self.is_maximized = False
        if self.is_maximized:
            return
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(0.35, self.persist_window_bounds)
            self._save_timer.daemon = True
            self._save_timer.start()

    def _push_ui_paused(self, paused: bool) -> None:
        self._ui_paused = bool(paused)
        if getattr(self, "telemetry", None) is not None:
            self.telemetry.set_paused(self._ui_paused)
        win = self.window
        if not win or self.quitting:
            return
        js_val = "true" if self._ui_paused else "false"
        js_code = (
            f"window.__initialUiPaused = {js_val}; "
            f"if (typeof window.setUiPaused === 'function') window.setUiPaused({js_val});"
        )

        def _send() -> None:
            try:
                if not self.quitting and self.window:
                    self.window.evaluate_js(js_code)
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def on_minimized(self) -> None:
        self._push_ui_paused(True)

    def on_restored(self) -> None:
        self._push_ui_paused(False)

    def minimize_window(self) -> None:
        self._push_ui_paused(True)
        if self.window:
            self.window.minimize()

    def start_drag(self) -> None:
        if self.is_maximized or not self.window:
            return
        hwnd = self._ensure_hwnd()
        if hwnd:
            start_native_drag(hwnd, window_uid=self.window.uid, on_drag_end=self.on_exit_size_move)

    def start_resize(self, hit_test_code: int) -> None:
        if self.is_maximized or not self.window:
            return
        hwnd = self._ensure_hwnd()
        if hwnd:
            begin_invoke_ui(self.window.uid, lambda: start_native_resize(hwnd, hit_test_code))

    def toggle_maximize(self) -> bool:
        """Maximise to monitor work area (never covering taskbar) or restore previous size/position."""
        cancel_native_drag()
        hwnd = self._ensure_hwnd()
        if not hwnd:
            return self.is_maximized

        if not self.is_maximized:
            bounds = self._current_logical_bounds()
            if bounds:
                x, y, w, h = bounds
                w = max(MIN_WIDTH, w)
                h = max(MIN_HEIGHT, h)
                x, y = clamp_window_position(x, y, w, h)
                self._restore_bounds = (x, y, w, h)
                save_settings(
                    {
                        "window_x": x,
                        "window_y": y,
                        "window_width": w,
                        "window_height": h,
                    }
                )
            work = get_monitor_work_area_physical(hwnd)
            if work:
                self.is_maximized = True
                self._programmatic_move_until = time.monotonic() + 0.45
                set_window_bounds_physical(hwnd, work[0], work[1], work[2], work[3])
            return self.is_maximized

        self.is_maximized = False
        self._programmatic_move_until = time.monotonic() + 0.45
        if self._restore_bounds:
            rx, ry, rw, rh = self._restore_bounds
        else:
            s = load_settings()
            rw = max(MIN_WIDTH, int(s.get("window_width") or DEFAULT_WIDTH))
            rh = max(MIN_HEIGHT, int(s.get("window_height") or DEFAULT_HEIGHT))
            raw_x = s.get("window_x")
            raw_y = s.get("window_y")
            rx = int(raw_x) if raw_x is not None else 80
            ry = int(raw_y) if raw_y is not None else 60

        rx, ry = clamp_window_position(rx, ry, rw, rh)
        scale = get_hwnd_scale(hwnd)
        set_window_bounds_physical(
            hwnd,
            int(round(rx * scale)),
            int(round(ry * scale)),
            int(round(rw * scale)),
            int(round(rh * scale)),
        )
        self.persist_window_bounds()
        return self.is_maximized

    def hide_to_tray(self) -> None:
        self.persist_window_bounds()
        self._push_ui_paused(True)
        if self.window:
            self.window.hide()

    def show_window(self) -> None:
        if not self.window:
            return
        self.window.show()
        self.window.restore()
        hwnd = self._ensure_hwnd()
        if not self._frameless_hooked:
            self.on_shown()
        else:
            apply_windows11_style(hwnd)
        focus_hwnd(hwnd)
        self._push_ui_paused(False)

    def quit_app(self) -> None:
        """Persist state, stop background tray/watchers, and close the window."""
        if self.quitting:
            return
        cancel_native_drag()
        self.persist_window_bounds()
        self.quitting = True
        self._stop_event.set()
        self.telemetry.stop()
        self.usage_tracker.stop()
        self.guard.release()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        # Guarantee process exit even if WinForms/WebView2 stalls when hidden to tray
        threading.Timer(2.5, lambda: os._exit(0)).start()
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

    def on_exit_size_move(self) -> None:
        """Persist non-maximised bounds once after a drag or resize completes."""
        if self.is_maximized:
            return
        t = threading.Thread(target=self.persist_window_bounds, daemon=True)
        t.start()

    def on_shown(self) -> None:
        """Apply Windows 11 DWM style and native edge/corner resize subclass on the UI thread."""
        hwnd = self._ensure_hwnd()
        if not hwnd:
            return
        self._frameless_hooked = True
        if self.window:
            begin_invoke_ui(
                self.window.uid,
                lambda: (
                    enable_frameless_resize(
                        hwnd, MIN_WIDTH, MIN_HEIGHT, on_exit_size_move=self.on_exit_size_move
                    ),
                    apply_windows11_style(hwnd),
                ),
            )
        else:
            enable_frameless_resize(
                hwnd, MIN_WIDTH, MIN_HEIGHT, on_exit_size_move=self.on_exit_size_move
            )
            apply_windows11_style(hwnd)

    def pick_folder(self) -> Optional[str]:
        if not self.window:
            return None
        try:
            res = self.window.create_file_dialog(webview.FOLDER_DIALOG)
            if isinstance(res, (list, tuple)) and res:
                return str(res[0])
            if isinstance(res, str) and res:
                return res
        except Exception:
            pass
        return None

    def _start_tray(self) -> None:
        icon_path = get_resource_dir() / "assets" / "app.ico"
        tray_image = Image.open(icon_path)
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda _icon, _item: self.show_window(), default=True),
            pystray.MenuItem("Quit", lambda _icon, _item: self.quit_app()),
        )
        self.tray = pystray.Icon("winstance", tray_image, APP_TITLE, menu)
        self.tray.run()

    def _watch_show_signals(self) -> None:
        while not self._stop_event.is_set():
            if self.guard.wait_for_show_signal(500):
                self.show_window()

    def on_webview_ready(self) -> None:
        """Start tray icon and single-instance wakeup listener once pywebview is ready."""
        if self.start_minimized:
            self._push_ui_paused(True)
        else:
            self.on_shown()
            self._push_ui_paused(False)

        tray_thread = threading.Thread(target=self._start_tray, daemon=True, name="TrayThread")
        tray_thread.start()

        signal_thread = threading.Thread(
            target=self._watch_show_signals, daemon=True, name="SingleInstanceWatcher"
        )
        signal_thread.start()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="WinStance")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start hidden in the system tray.",
    )
    parser.add_argument(
        "--sandbox-cleaner",
        action="store_true",
        help="Use isolated dummy folders and mocked Recycle Bin for safe Storage Advisor testing.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    guard = SingleInstanceGuard()
    if guard.already_running:
        guard.signal_existing()
        guard.release()
        return

    if not has_webview2_runtime():
        guard.release()
        show_fatal_error(
            APP_TITLE,
            "Microsoft Edge WebView2 Runtime is required to run WinStance.\n\n"
            "Please install the Microsoft Edge WebView2 Evergreen Runtime and launch the app again.",
        )
        return

    sync_startup_path_if_enabled()

    settings = load_settings()
    width = max(MIN_WIDTH, int(settings.get("window_width") or DEFAULT_WIDTH))
    height = max(MIN_HEIGHT, int(settings.get("window_height") or DEFAULT_HEIGHT))
    raw_x = settings.get("window_x")
    raw_y = settings.get("window_y")

    x: Optional[int] = None
    y: Optional[int] = None
    if isinstance(raw_x, (int, float)) and isinstance(raw_y, (int, float)):
        x, y = clamp_window_position(int(raw_x), int(raw_y), width, height)

    idle_min = int(settings.get("idle_threshold_min") or 5)
    telemetry = TelemetrySampler(history_seconds=60)
    telemetry.start()
    usage_tracker = UsageTracker(idle_threshold_min=idle_min)
    usage_tracker.start()

    res_dir = get_resource_dir()
    sandbox_root = get_data_dir() / "test_sandbox" if getattr(sys, "frozen", False) else res_dir / "test_sandbox"
    sandbox_cleaner = SandboxCleanerBackend(sandbox_root) if args.sandbox_cleaner else None

    runtime = AppRuntime(
        start_minimized=args.minimized,
        guard=guard,
        telemetry=telemetry,
        usage_tracker=usage_tracker,
    )
    api = WinStanceAPI(
        telemetry=telemetry,
        usage_tracker=usage_tracker,
        on_minimize=runtime.minimize_window,
        on_toggle_maximize=runtime.toggle_maximize,
        on_is_maximized=lambda: runtime.is_maximized,
        on_start_drag=runtime.start_drag,
        on_start_resize=runtime.start_resize,
        on_pick_folder=runtime.pick_folder,
        on_hide_to_tray=runtime.hide_to_tray,
        sandbox_cleaner=sandbox_cleaner,
    )

    ui_url = (res_dir / "ui" / "index.html").as_uri()
    icon_path = str(res_dir / "assets" / "app.ico")
    bg_color = "#F3F4F6" if settings.get("theme") == "light" else ("#000000" if settings.get("theme") == "high_contrast" else "#0B0B0D")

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
        background_color=bg_color,
    )
    runtime.window = window
    window.events.closing += runtime.on_closing
    window.events.shown += runtime.on_shown
    window.events.minimized += runtime.on_minimized
    window.events.restored += runtime.on_restored
    window.events.maximized += runtime.on_restored

    try:
        webview_storage = get_data_dir() / "webview2"
        webview_storage.mkdir(parents=True, exist_ok=True)
        webview.start(
            func=runtime.on_webview_ready,
            icon=icon_path,
            debug=False,
            storage_path=str(webview_storage),
        )
    finally:
        runtime.quitting = True
        runtime._stop_event.set()
        telemetry.stop()
        usage_tracker.stop()
        guard.release()


if __name__ == "__main__":
    main()
