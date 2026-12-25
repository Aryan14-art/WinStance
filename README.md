# Laptop Manager

A lightweight Windows 11 desktop utility for real-time hardware telemetry, accurate screen-time / app-usage tracking, drive health overview, and safe temp/cache cleanup — built with Python, `pywebview` (Microsoft Edge WebView2), and native Win32 APIs.

## Features

- **Overview**: Live CPU, Memory, NVIDIA GPU, and Disk Active Time ring gauges, 60-second CPU & RAM history, top processes by private working set and CPU, Battery status & health, Today's Active Screen Time & Windows uptime, Primary Drive bar, and optional "Start with Windows" tray launch.
- **Performance**: 60-second sparklines for CPU, Memory, GPU, and Disk with clocks, temperatures (when exposed by hardware/drivers), and Read/Write throughput.
- **Usage**: Digital Wellbeing-style daily and weekly screen-time history broken down by active desktop use vs. video playback (SMTC / display-required), 24-hour chart, per-app totals and share, click-any-app daily history, and idle detection covering keyboard, mouse, and XInput game controllers.
- **Storage**: Mounted fixed/removable drives, free/used space, filesystem, and volume labels.
- **Cleaner (Storage Advisor)**: Fast, read-only cleanup advisor that suggests unused installers, large or stale files (`.zip`, `.iso`, `.exe`, `.msi`, `>= 50 MB`), grouped cache folders (browser caches, `%LOCALAPPDATA%\Temp`, GPU shader caches, crash dumps, and dev caches), installed programs (`EstimatedSize`), and current Recycle Bin usage — with search/age/size/sort filters, `"Why suggested"` context, and one-click **Open in Explorer**, **Copy Path**, **Apps & Features**, **Storage Sense**, or **Recycle Bin** shortcuts. Never deletes, modifies, or recycles any file automatically.

## Privacy Statement

- **100% local**: All telemetry, SQLite usage history, cleaner logs, and settings stay in `%LOCALAPPDATA%\LaptopManager\`. Nothing is uploaded anywhere.
- **No window titles or website URLs**: The usage tracker records only executable names (e.g., `brave.exe`, `code.exe`) and whether an active video/SMTC session is playing — never page titles, window captions, or visited websites.
- **No keystrokes or controller inputs stored**: Keyboard, mouse, and XInput game controller polling records only the timestamp of the last activity.
- **Read-only cleaner advisor**: Storage Advisor never deletes, moves, or modifies any file. It skips symlinks, NTFS junctions, browser passwords/cookies/history/site storage, and Laptop Manager's own folders, and lets you inspect exact paths or jump to File Explorer / Windows Settings manually.

## Screenshots Checklist

> Add captured screenshots to `docs/screenshots/` before publishing on GitHub:
- `docs/screenshots/overview.png` — Main Overview tab (default & compact sizes)
- `docs/screenshots/performance.png` — 60-second sparklines
- `docs/screenshots/usage.png` — Weekly & 24-hour Digital Wellbeing history
- `docs/screenshots/storage.png` — Drive capacity cards
- `docs/screenshots/cleaner.png` — Storage Advisor showing reclaimable space suggestions, filters, and Explorer actions

## Requirements

- **OS**: Windows 10/11 (64-bit) with **Microsoft Edge WebView2 Evergreen Runtime** installed (pre-installed on Windows 11).
- **Running from source**: **Python 3.12.10** (64-bit) and dependencies pinned in [`requirements.txt`](requirements.txt).
- **Optional hardware telemetry**: NVIDIA GPU metrics require an NVIDIA driver (`nvml.dll`). Non-NVIDIA systems, desktops without a battery, and systems without exposed CPU thermal zones show `"Not available"` cleanly.

## Run From Source

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

Optional CLI flags:
- `--minimized`: Launch hidden to the system tray.
- `--sandbox-cleaner`: Run Cleaner against an isolated dummy `test_sandbox/` folder with a mocked Recycle Bin for safe UI testing.
- `LAPTOP_MANAGER_DATA_DIR=<dir>`: Override `%LOCALAPPDATA%\LaptopManager` for isolated testing.

## Build Standalone Executable

```powershell
.\.venv\Scripts\python.exe build_exe.py
```

Output is built in `dist\LaptopManager\LaptopManager.exe`. See [`RELEASE.md`](RELEASE.md) for packaging, installer compilation, and SHA-256 verification steps.

## Install

- **Installer (recommended)**: Run `LaptopManager-Setup.exe` built from [`installer/LaptopManager.iss`](installer/LaptopManager.iss). Installs per-user under `%LOCALAPPDATA%\Programs\Laptop Manager` without administrator rights and creates a Start Menu shortcut. Uninstalling asks before removing `%LOCALAPPDATA%\LaptopManager` data and defaults to keeping it.
- **Portable**: Extract the `LaptopManager` release `.zip` anywhere and launch `LaptopManager.exe`.

## Known Limits & Accuracy Notes

- **Usage accuracy**: Active screen time pauses during idle (>= 5 minutes without keyboard, mouse, or XInput controller input, and backdates across the idle gap, screen-off, lock, or sleep). Post-upgrade days preserve exact equality `day total = sum(apps) = sum(hours)`; legacy pre-upgrade days are labeled `"Hourly detail not recorded"` (`"Not recorded"` for video time), and the upgrade transition day is labeled `"Partial"`.
- **Single-day completeness**: Partially tracked days or weeks containing `"At least"` days are explicitly marked rather than extrapolated or compared as percentages.
- **System metrics**: CPU % uses Win32 `GetSystemTimes` kernel/user/idle deltas; process RAM uses Windows `WorkingSetPrivateSize` (private working set, matching Task Manager).
- **CPU temperature / GPU**: Windows does not expose standard unprivileged CPU temperature sensors on all hardware; when ACPI `MSAcpi_ThermalZoneTemperature` / NVML is unavailable without admin rights, Laptop Manager reports `"Not available"` rather than guessing.
