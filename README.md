# WinStance

[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%2F%2011-blue)](#requirements)
[![Python](https://img.shields.io/badge/python-3.12.10-3776AB)](#run-from-source)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Privacy](https://img.shields.io/badge/privacy-100%25%20local-e5233d)](#privacy-statement)

A lightweight, privacy-first Windows 10/11 desktop utility for real-time hardware telemetry (CPU, Memory, NVIDIA/AMD/Intel GPU, Disk, Network, Battery), accurate Digital Wellbeing screen-time tracking, drive capacity overview, and a read-only Storage Advisor — built with Python, `pywebview` (Microsoft Edge WebView2), and native Win32 APIs for both laptops and desktop PCs.

**[Download for Windows (WinStance-Setup.exe)](https://github.com/Aryan14-art/WinStance/releases/latest/download/WinStance-Setup.exe)** — Per-user Windows installer (no administrator rights required).

> **Note on Windows SmartScreen:** Because `WinStance-Setup.exe` is an open-source build without a paid code-signing certificate, Windows SmartScreen may show an *"unrecognized app"* prompt on first launch. Click **More info** → **Run anyway** to install. You can verify the download checksum in the release's `SHA256.txt` or build from source below.

## Features

- **Overview**: Live CPU, Memory, universal GPU (NVIDIA/AMD/Intel via DXGI + PDH, with NVML when available), and Disk Active Time ring gauges, 60-second CPU & RAM history, top processes by private working set and CPU, Battery status & health (automatically showing live **Network** Down/Up Mbps on desktop PCs without a battery), Today's Active Screen Time & Windows uptime, Primary Drive bar with low-space alerts, theme switcher (**Dark / Light / High Contrast**), and optional "Start with Windows" tray launch.
- **Performance**: Compact 60-second sparklines for CPU, Memory, GPU, Disk, and Network throughput (`↓ / ↑ Mbps`) with clocks, temperatures (when exposed by hardware/drivers), and Read/Write throughput.
- **Usage**: Digital Wellbeing-style daily and weekly screen-time history broken down by active desktop use vs. video playback (SMTC / display-required), 24-hour chart, per-app totals and share, click-any-app daily history, configurable idle timeout (`2 / 5 / 10 / 15 min`), one-click **CSV Export**, and idle detection covering keyboard, mouse, and XInput game controllers.
- **Storage**: Mounted fixed/removable drives, free/used space, filesystem, volume labels, and `<10%` / `<5%` low-space warnings.
- **Cleaner (Storage Advisor)**: Fast, read-only cleanup advisor resolving Windows Known Folders (even when relocated to `D:`/`E:` or OneDrive), custom folders/drives, configurable large-file scan threshold (`25–250 MB`), unused installers, grouped cache folders (browser caches, `%LOCALAPPDATA%\Temp`, GPU shader caches, crash dumps, and dev caches), installed programs (`EstimatedSize`), Recycle Bin usage, persistent Ignored items, automatic pruning when files are deleted in Explorer, and one-click **Open in Explorer**, **Copy Path**, **Apps & Features**, **Storage Sense**, or **Recycle Bin** shortcuts.

## Screenshots

| Overview | Performance |
| --- | --- |
| ![WinStance Overview](docs/screenshots/overview.png) | ![WinStance Performance](docs/screenshots/performance.png) |

| Usage | Storage |
| --- | --- |
| ![WinStance Usage](docs/screenshots/usage.png) | ![WinStance Storage](docs/screenshots/storage.png) |

| Cleaner (Storage Advisor) |
| --- |
| ![WinStance Storage Advisor](docs/screenshots/cleaner.png) |

## Privacy Statement

- **100% local**: All telemetry, SQLite usage history, cleaner logs, and settings stay in `%LOCALAPPDATA%\WinStance\` (automatically preserving existing `%LOCALAPPDATA%\LaptopManager\` history on first launch). Nothing is uploaded anywhere.
- **No window titles or website URLs**: The usage tracker and CSV export record only executable names (e.g., `brave.exe`, `code.exe`) and active/video durations — never page titles, window captions, or visited websites.
- **No keystrokes or controller inputs stored**: Keyboard, mouse, and XInput game controller polling records only the timestamp of the last activity.
- **Read-only cleaner advisor**: Storage Advisor never deletes, moves, or modifies any file automatically. It skips symlinks, NTFS junctions, browser passwords/cookies/history/site storage, and WinStance's own folders. See [`SECURITY.md`](SECURITY.md).

## Requirements

- **OS**: Windows 10/11 (64-bit) with **Microsoft Edge WebView2 Evergreen Runtime** installed (pre-installed on Windows 11).
- **Running from source**: **Python 3.12.10** (64-bit) and dependencies pinned in [`requirements.txt`](requirements.txt).
- **Optional hardware telemetry**: Live GPU usage and Dedicated VRAM use Windows DXGI + Performance Counters across NVIDIA, AMD, and Intel GPUs (`nvml.dll` is used when available for NVIDIA temperature and clock). Systems without exposed thermal sensors report `"Not available"` cleanly.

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
- `WINSTANCE_DATA_DIR=<dir>`: Override `%LOCALAPPDATA%\WinStance` for isolated testing (`LAPTOP_MANAGER_DATA_DIR` also supported).

## Build Standalone Executable

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm WinStance.spec
```

Output is built in `dist\WinStance\WinStance.exe`. See [`RELEASE.md`](RELEASE.md) for packaging, installer compilation, and SHA-256 verification steps.

## Install

- **Installer (recommended)**: Download and run [`WinStance-Setup.exe`](https://github.com/Aryan14-art/WinStance/releases/latest/download/WinStance-Setup.exe) (or compile [`installer/WinStance.iss`](installer/WinStance.iss) locally with Inno Setup). Installs per-user under `%LOCALAPPDATA%\Programs\WinStance` without administrator rights, creates a Start Menu shortcut, cleans up WinStance's startup registry entry on uninstall, and asks before removing `%LOCALAPPDATA%\WinStance` data (defaulting to keeping it).
- **Portable (GitHub Releases)**: Download and extract `WinStance-v1.0.2-win64-portable.zip` from GitHub Releases anywhere and launch `WinStance.exe`.

## Known Limits & Accuracy Notes

- **Usage accuracy**: Active screen time pauses during idle (configurable `2 / 5 / 10 / 15` minutes, default `5m`, without keyboard, mouse, or XInput controller input, and backdates across the idle gap, screen-off, lock, or sleep). Post-upgrade days preserve exact equality `day total = sum(apps) = sum(hours)`; legacy pre-upgrade days are labeled `"Hourly detail not recorded"` (`"Not recorded"` for video time), and the upgrade transition day is labeled `"Partial"`.
- **Single-day completeness**: Partially tracked days or weeks containing `"At least"` days are explicitly marked rather than extrapolated or compared as percentages.
- **System metrics**: CPU % uses Win32 `GetSystemTimes` kernel/user/idle deltas; process RAM uses Windows `WorkingSetPrivateSize` (private working set, matching Task Manager).
- **CPU temperature / GPU**: Windows does not expose standard unprivileged CPU temperature sensors on all hardware, nor non-NVIDIA GPU temperatures/clocks without kernel drivers; when unavailable without admin rights, WinStance reports `"Not available"` rather than guessing.

## Contributing

Contributions are welcome! Please read [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a Pull Request, and make sure the full test suite passes (`python -m unittest discover -s tests -v`).

## License

Licensed under the [MIT License](LICENSE).
