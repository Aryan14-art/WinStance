# Release & Packaging Guide

Exact reproducible steps to verify, build, package, and checksum WinStance on Windows 10/11 using **Python 3.12.10**.

## 1. Run Full Verification Before Packaging

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Confirm all unit tests pass (`OK`, zero failures/skips) before building.

## 2. Build Standalone App Folder (`dist\WinStance\`)

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm WinStance.spec
```

Verify `dist\WinStance\WinStance.exe` exists and launch/check cleanly only against an isolated temp data directory (`WINSTANCE_DATA_DIR`) and `--sandbox-cleaner`.

## 3. Create Portable Zip Archive

```powershell
$version = "v1.0.1"
Compress-Archive -Path ".\dist\WinStance\*" -DestinationPath ".\dist\WinStance-$version-win64-portable.zip" -Force
```

## 4. (Optional) Compile Per-User Windows Installer (`Inno Setup 6`)

```powershell
iscc .\installer\WinStance.iss
```

Produces `dist\WinStance-Setup-v1.0.1.exe` (per-user install, no admin rights required).

## 5. Generate SHA-256 Checksums

```powershell
Get-FileHash -Path ".\dist\WinStance-$version-win64-portable.zip" -Algorithm SHA256 | Format-List
Get-FileHash -Path ".\dist\WinStance-Setup-v1.0.1.exe" -Algorithm SHA256 | Format-List
```

Save the hash output alongside release assets (`WinStance-v1.0.1-SHA256.txt`) so users can verify downloads:

```powershell
(Get-FileHash ".\dist\WinStance-$version-win64-portable.zip" -Algorithm SHA256).Hash
```
