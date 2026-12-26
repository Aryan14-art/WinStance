"""Manage optional 'Start with Windows' registration via HKCU Run (no admin required)."""

from __future__ import annotations

from pathlib import Path
import sys
import winreg

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_RUN_NAME = "WinStance"
LEGACY_APP_RUN_NAME = "Laptop Manager"


def get_packaged_exe_path() -> Path:
    """Return the path to WinStance.exe for startup registration."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return (Path(__file__).resolve().parent.parent / "dist" / "WinStance" / "WinStance.exe").resolve()


def build_startup_command() -> str:
    """Build the command string used when launching silently at Windows sign-in (WinStance.exe only)."""
    return f'"{get_packaged_exe_path()}" --minimized'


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
    if enabled and not get_packaged_exe_path().exists():
        return is_startup_enabled(), "WinStance.exe is not built yet; build it before enabling Start with Windows."
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE | winreg.KEY_READ
        ) as key:
            try:
                winreg.DeleteValue(key, LEGACY_APP_RUN_NAME)
            except FileNotFoundError:
                pass
            if enabled:
                cmd = build_startup_command()
                winreg.SetValueEx(key, APP_RUN_NAME, 0, winreg.REG_SZ, cmd)
                return True, "Start with Windows enabled (launches WinStance.exe silently to tray)."
            try:
                winreg.DeleteValue(key, APP_RUN_NAME)
            except FileNotFoundError:
                pass
            return False, "Start with Windows disabled."
    except OSError as exc:
        return is_startup_enabled(), f"Could not update Windows startup setting: {exc}"


def sync_startup_path_if_enabled() -> bool:
    """If Start with Windows is already enabled, ensure its Run entry points to WinStance.exe --minimized."""
    exe_path = get_packaged_exe_path()
    if not exe_path.exists():
        return False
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
