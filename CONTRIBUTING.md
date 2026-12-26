# Contributing to WinStance

Thank you for helping improve **WinStance**! Please follow the guidelines below so changes stay safe, accurate, and privacy-respecting for every Windows user.

## Development Setup

Requirements:
- Windows 10 or Windows 11 (64-bit) with Microsoft Edge WebView2 Runtime
- Python **3.12.10** (64-bit)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Safe Testing Rules

- **Never run automated tests against your personal `%LOCALAPPDATA%\WinStance` folder**: use the `WINSTANCE_DATA_DIR` environment variable to point to a temporary directory.
- **Keep Storage Advisor strictly read-only**: `WinStance` intentionally never deletes, moves, or modifies user files automatically — it inspects sizes/ages safely (skipping symlinks/junctions and protected directories) and opens Windows Explorer / Settings so the user decides.
- Use `--sandbox-cleaner` when testing the Cleaner UI manually or via automation:

```powershell
python main.py --sandbox-cleaner
```

## Running the Test Suite

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

All tests must pass without skipped or relaxed assertions before opening a Pull Request.

## Code & UI Guidelines

- Preserve WinStance's strict **100% local privacy contract**: never collect window titles, browser URLs, keystrokes, or controller button values, and never send telemetry over the network.
- Keep interactive UI controls at least `32x32` CSS pixels with clear `:focus-visible` outlines across Dark, Light, and High Contrast themes.
- Avoid hardcoding personal usernames, drives, or machine-specific hardware assumptions (ensure systems without NVIDIA GPUs, batteries, or CPU temp sensors degrade cleanly to `"Not available"`).
