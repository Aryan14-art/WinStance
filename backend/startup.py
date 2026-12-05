"""Manage optional 'Start with Windows' registration via HKCU Run (no admin required)."""

from __future__ import annotations

from pathlib import Path
import sys
import winreg

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_RUN_NAME = "Laptop Manager"


def build_startup_command() -> str:
    """Build the command string used when launching silently at Windows sign-in."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'

    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else exe
    main_script = Path(__file__).resolve().parent.parent / "main.py"
    return f'"{runner}" "{main_script}" --minimized'


def is_startup_enabled() -> bool:
    """Return True if the HKCU Run entry currently exists."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_RUN_NAME)
            return True
    except OSError:
        return False


def set_startup_enabled(enabled: bool) -> tuple[bool, str]:
    """Enable or disable the HKCU Run entry; returns (actual_state, status_note)."""
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE | winreg.KEY_READ
        ) as key:
            if enabled:
                cmd = build_startup_command()
                winreg.SetValueEx(key, APP_RUN_NAME, 0, winreg.REG_SZ, cmd)
                return True, "Start with Windows enabled (launches silently to system tray)."
            try:
                winreg.DeleteValue(key, APP_RUN_NAME)
            except FileNotFoundError:
                pass
            return False, "Start with Windows disabled."
    except OSError as exc:
        return is_startup_enabled(), f"Could not update Windows startup setting: {exc}"


def sync_startup_path_if_enabled() -> bool:
    """If Start with Windows is already enabled, ensure its Run entry points to this executable."""
    expected = build_startup_command()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
        ) as key:
            current, _ = winreg.QueryValueEx(key, APP_RUN_NAME)
            if str(current) != expected:
                winreg.SetValueEx(key, APP_RUN_NAME, 0, winreg.REG_SZ, expected)
                return True
    except OSError:
        pass
    return False
