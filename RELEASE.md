# Release & Packaging Guide

Exact reproducible steps to verify, build, package, and checksum Laptop Manager on Windows 11 using **Python 3.12.10**.

## 1. Run Full Verification Before Packaging

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Confirm all unit tests pass (`OK`, zero failures/skips) before building.

## 2. Build Standalone App Folder (`dist\LaptopManager\`)

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm LaptopManager.spec
```

Verify `dist\LaptopManager\LaptopManager.exe` exists and launch/check cleanly only against an isolated temp data directory (`LAPTOP_MANAGER_DATA_DIR`) and `--sandbox-cleaner`.

## 3. Create Portable Zip Archive

```powershell
$version = "v0.9.0"
Compress-Archive -Path ".\dist\LaptopManager\*" -DestinationPath ".\dist\LaptopManager-$version-win64-portable.zip" -Force
```

## 4. (Optional) Compile Per-User Windows Installer (`Inno Setup 6`)

```powershell
iscc .\installer\LaptopManager.iss
```

Produces `dist\LaptopManager-Setup-v0.9.0.exe` (per-user install, no admin rights required).

## 5. Generate SHA-256 Checksums

```powershell
Get-FileHash -Path ".\dist\LaptopManager-$version-win64-portable.zip" -Algorithm SHA256 | Format-List
Get-FileHash -Path ".\dist\LaptopManager-Setup-v0.9.0.exe" -Algorithm SHA256 | Format-List
```

Save the hash output alongside the GitHub Release assets (`LaptopManager-v0.9.0-SHA256.txt`) so users can verify downloads:

```powershell
(Get-FileHash ".\dist\LaptopManager-$version-win64-portable.zip" -Algorithm SHA256).Hash
```
