"""Stage 6 build script: package Laptop Manager into a Windows .exe and Desktop shortcut."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT_DIR = Path(__file__).resolve().parent
DIST_APP_DIR = ROOT_DIR / "dist" / "LaptopManager"
EXE_PATH = DIST_APP_DIR / "LaptopManager.exe"
ICON_PATH = ROOT_DIR / "assets" / "app.ico"


def build_executable() -> Path:
    """Build dist/LaptopManager/LaptopManager.exe with PyInstaller (--onedir --noconsole)."""
    pyinstaller_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "LaptopManager",
        "--icon",
        str(ICON_PATH),
        "--add-data",
        f"{ROOT_DIR / 'ui'};ui",
        "--add-data",
        f"{ROOT_DIR / 'assets'};assets",
        "--collect-all",
        "webview",
        "--hidden-import",
        "pystray._win32",
        "--hidden-import",
        "clr_loader",
        "--hidden-import",
        "pythonnet",
        "--hidden-import",
        "pynvml",
        "--hidden-import",
        "send2trash.win",
        "--hidden-import",
        "send2trash.win.modern",
        "--hidden-import",
        "send2trash.win.legacy",
        str(ROOT_DIR / "main.py"),
    ]
    subprocess.run(pyinstaller_cmd, cwd=str(ROOT_DIR), check=True)
    if not EXE_PATH.exists():
        raise FileNotFoundError(f"Expected built executable not found: {EXE_PATH}")
    return EXE_PATH


def get_desktop_dir() -> Path:
    """Resolve the active Windows Desktop folder (handles OneDrive Desktop redirection)."""
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    desktop = proc.stdout.strip()
    if desktop:
        return Path(desktop)
    return Path.home() / "Desktop"


def create_desktop_shortcut(target_exe: Path = EXE_PATH) -> Path:
    """Create/update 'Laptop Manager.lnk' on the user's Desktop."""
    desktop_dir = get_desktop_dir()
    desktop_dir.mkdir(parents=True, exist_ok=True)
    shortcut_path = desktop_dir / "Laptop Manager.lnk"

    ps_esc = lambda s: str(s).replace("'", "''")
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{ps_esc(shortcut_path)}'); "
        f"$sc.TargetPath = '{ps_esc(target_exe)}'; "
        f"$sc.WorkingDirectory = '{ps_esc(target_exe.parent)}'; "
        f"$sc.IconLocation = '{ps_esc(target_exe)},0'; "
        "$sc.Description = 'Laptop Manager'; "
        "$sc.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        check=True,
    )
    if not shortcut_path.exists():
        raise FileNotFoundError(f"Failed to create shortcut: {shortcut_path}")
    return shortcut_path


def main() -> None:
    exe = build_executable()
    shortcut = create_desktop_shortcut(exe)
    print(f"Built executable: {exe}")
    print(f"Desktop shortcut: {shortcut}")


if __name__ == "__main__":
    main()
