"""Read-only Storage Advisor engine: installers, large/old files, grouped caches, installed apps, and Explorer navigation."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import hashlib
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Optional

import winreg

import psutil

from backend.config import get_data_dir, get_resource_dir

shell32 = ctypes.windll.shell32
ole32 = ctypes.windll.ole32

_KNOWN_FOLDER_GUIDS = {
    "Downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "Desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "Videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "Documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
}

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
CREATE_NO_WINDOW = 0x08000000
DEFAULT_PAGE_SIZE = 50
TEMP_MIN_AGE_SECONDS = 86400.0  # 24 hours (created AND modified must both exceed 24h)
DEFAULT_LARGE_FILE_MIN_BYTES = 50 * 1024 * 1024  # 50 MB
DEFAULT_ARCHIVE_MIN_BYTES = 25 * 1024 * 1024  # 25 MB
DEFAULT_DEV_CACHE_MIN_BYTES = 5 * 1024 * 1024  # 5 MB

ADVISOR_CATEGORIES = (
    "All",
    "Installers",
    "Large & Old Files",
    "Caches & Temp",
    "Installed Programs",
)

INSTALLER_EXTENSIONS = {".exe", ".msi", ".msix", ".msixbundle", ".cab"}
INSTALLER_HINT_TOKENS = ("setup", "install", "installer", "update", "redist", "vc_redist", "bootstrap")
ARCHIVE_AND_IMAGE_EXTENSIONS = {
    ".zip",
    ".7z",
    ".rar",
    ".iso",
    ".img",
    ".vhd",
    ".vhdx",
    ".tar",
    ".gz",
    ".xz",
}
SHORTCUT_EXTENSIONS = {".lnk", ".url"}

CHROMIUM_CACHE_SUBDIRS = (
    ("Cache", "Cache_Data"),
    ("Cache",),
    ("Code Cache",),
    ("GPUCache",),
    ("DawnGraphiteCache",),
    ("DawnWebGPUCache",),
    ("DawnCache",),
    ("ShaderCache",),
    ("GrShaderCache",),
    ("Media Cache",),
)

FIREFOX_CACHE_SUBDIRS = (
    "cache2",
    "startupCache",
    "jumpListCache",
    "thumbnails",
)

FORBIDDEN_BROWSER_DIRS = {
    "local storage",
    "session storage",
    "indexeddb",
    "service worker",
    "webstorage",
    "databases",
    "file system",
    "storage",
}

FORBIDDEN_FILENAMES = {
    "cookies",
    "cookies-journal",
    "login data",
    "login data for account",
    "history",
    "history-journal",
    "bookmarks",
    "web data",
    "logins.json",
    "key4.db",
    "key3.db",
    "cookies.sqlite",
    "places.sqlite",
    "formhistory.sqlite",
    "webappsstore.sqlite",
}

SKIP_WALK_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "$recycle.bin",
    "system volume information",
    "ebwebview",
    "pywebview",
}

BROWSER_PROCESS_MAP = {
    "chrome.exe": "Google Chrome",
    "msedge.exe": "Microsoft Edge",
    "brave.exe": "Brave",
    "firefox.exe": "Firefox",
    "opera.exe": "Opera",
    "vivaldi.exe": "Vivaldi",
}

INSTALLER_EXACT_EXES = {
    "msiexec.exe",
    "winget.exe",
    "wusa.exe",
    "setup.exe",
    "setup.tmp",
    "unins000.exe",
}

ALLOWED_SETTINGS_SHORTCUTS = {
    "apps": "ms-settings:appsfeatures",
    "storage": "ms-settings:storagesense",
    "recycle_bin": "shell:RecycleBinFolder",
}


class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("i64Size", ctypes.c_longlong),
        ("i64NumItems", ctypes.c_longlong),
    ]


@dataclass
class ScanTarget:
    category: str
    path: Path


def get_cleaner_log_path(log_path: Optional[Path] = None) -> Path:
    """Return the path to the local cleaner/advisor activity log."""
    path = log_path or (get_data_dir() / "cleaner.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


CLEANER_LOG_MAX_BYTES = 512 * 1024


def append_cleaner_log(
    action: str,
    detail: str,
    log_path: Optional[Path] = None,
    max_bytes: int = CLEANER_LOG_MAX_BYTES,
) -> None:
    """Append a timestamped audit line to cleaner.log, rotating to cleaner.log.1 over max_bytes."""
    target = get_cleaner_log_path(log_path)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {action}: {detail}\n"
    try:
        if max_bytes > 0 and target.exists() and target.stat().st_size >= max_bytes:
            backup = target.with_name(f"{target.name}.1")
            os.replace(target, backup)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def read_cleaner_log(limit: int = 80, log_path: Optional[Path] = None) -> list[str]:
    """Return the most recent log lines from cleaner.log."""
    target = get_cleaner_log_path(log_path)
    if not target.exists():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-limit:]
    except OSError:
        return []


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or NTFS junction / reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def _has_no_reparse_ancestors(path: Path) -> bool:
    """Return True iff path and every existing parent folder up to drive root have no reparse points."""
    cur = path
    while True:
        if cur.exists() and is_reparse_or_symlink(cur):
            return False
        if cur.parent == cur:
            break
        cur = cur.parent
    return True


def is_shortcut_file(path: Path) -> bool:
    """Return True for Windows shortcut files (.lnk, .url)."""
    return path.suffix.lower() in SHORTCUT_EXTENSIONS


def get_protected_app_roots() -> list[Path]:
    """Return resolved directories belonging to WinStance that scans must never suggest."""
    roots: list[Path] = []
    candidates: list[Path] = [get_data_dir(create=False)]
    res_dir = get_resource_dir()
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent)
        if hasattr(sys, "_MEIPASS"):
            candidates.append(Path(sys._MEIPASS))
        candidates.append(res_dir)
    else:
        for sub in ("backend", "ui", "assets", "dist", "build", "tests", ".venv"):
            candidates.append(res_dir / sub)

    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved not in roots:
                roots.append(resolved)
        except OSError:
            continue
    return roots


def is_app_protected_path(
    path: Path, protected_roots: Optional[list[Path]] = None
) -> bool:
    """Return True if path is inside Laptop Manager, its data/webview dir, or a PyInstaller _MEI* temp dir."""
    parts_lower = [p.lower() for p in path.parts]
    if any(p.startswith("_mei") for p in parts_lower):
        return True
    if any(p in ("ebwebview", "pywebview") for p in parts_lower):
        return True

    try:
        if (
            path.name.lower().startswith("tmp")
            and path.is_dir()
            and (path / "EBWebView").exists()
        ):
            return True
    except OSError:
        pass

    roots = protected_roots if protected_roots is not None else get_protected_app_roots()
    try:
        resolved = path.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(path)))

    for root in roots:
        if resolved == root or resolved.is_relative_to(root):
            return True
    return False


def is_sensitive_browser_path(path: Path) -> bool:
    """Return True if path belongs to passwords, cookies, history, or site storage."""
    lower_name = path.name.lower()
    if lower_name in FORBIDDEN_FILENAMES:
        return True
    parts_lower = {p.lower() for p in path.parts}
    return bool(parts_lower & FORBIDDEN_BROWSER_DIRS)


def _make_item_id(prefix: str, key: str) -> str:
    digest = hashlib.sha1(f"{prefix}:{key}".encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _format_size_human(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    kb = num_bytes / 1024.0
    if kb < 1024:
        return f"{kb:.1f} KB"
    mb = kb / 1024.0
    if mb < 1024:
        return f"{mb:.1f} MB"
    return f"{mb / 1024.0:.2f} GB"


def _format_age_label(age_days: float) -> str:
    if age_days < 1.0:
        return "< 24 hours ago"
    whole = int(age_days)
    if whole == 1:
        return "1 day ago"
    return f"{whole} days ago"


def detect_running_browsers() -> list[str]:
    """Return friendly names of running web browsers so the UI can warn before manual cache cleanup."""
    found: set[str] = set()
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name in BROWSER_PROCESS_MAP:
                found.add(BROWSER_PROCESS_MAP[name])
    except Exception:
        pass
    return sorted(found)


def detect_running_installers() -> list[str]:
    """Return names of running installer or setup processes."""
    found: set[str] = set()
    try:
        for proc in psutil.process_iter(["name"]):
            raw_name = proc.info.get("name") or ""
            lower_name = raw_name.lower()
            if not lower_name:
                continue
            if (
                lower_name in INSTALLER_EXACT_EXES
                or ("setup" in lower_name and lower_name.endswith(".exe"))
                or ("installer" in lower_name and lower_name.endswith(".exe"))
            ):
                found.add(raw_name)
    except Exception:
        pass
    return sorted(found)


def query_recycle_bin_summary() -> dict[str, Any]:
    """Read Windows Recycle Bin total item count and size via SHQueryRecycleBinW (<1 ms)."""
    total_count = 0
    total_size_bytes = 0
    try:
        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
        if shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            total_count = max(0, int(info.i64NumItems))
            total_size_bytes = max(0, int(info.i64Size))
    except Exception:
        pass
    return {
        "recycle_bin_count": total_count,
        "recycle_bin_size_bytes": total_size_bytes,
        "recycle_bin_size_mb": round(total_size_bytes / (1024 * 1024), 1),
    }


def _resolve_local_appdata(local_app_data: Optional[Path] = None) -> Path:
    if local_app_data is not None:
        return Path(local_app_data)
    env_lad = os.environ.get("LOCALAPPDATA")
    return Path(env_lad) if env_lad else (Path.home() / "AppData" / "Local")


def _resolve_user_profile(user_profile: Optional[Path] = None) -> Path:
    if user_profile is not None:
        return Path(user_profile)
    env_home = os.environ.get("USERPROFILE")
    return Path(env_home) if env_home else Path.home()


class _WIN_GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _resolve_known_user_folder(name: str, fallback_home: Path) -> Path:
    """Resolve relocated Windows Known Folders (e.g. Downloads on D:\\ or OneDrive) cleanly."""
    guid_str = _KNOWN_FOLDER_GUIDS.get(name)
    if guid_str:
        try:
            guid = _WIN_GUID()
            if ole32.IIDFromString(guid_str, ctypes.byref(guid)) == 0:
                ppsz = ctypes.c_wchar_p()
                hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(ppsz))
                if ppsz.value:
                    val = str(ppsz.value)
                    ole32.CoTaskMemFree(ppsz)
                    if hr == 0 and val:
                        p = Path(val)
                        if p.exists():
                            return p
                elif ppsz:
                    ole32.CoTaskMemFree(ppsz)
        except Exception:
            pass
    return fallback_home / name


def validate_custom_advisor_folder(raw_path: str) -> tuple[bool, Optional[Path], Optional[str]]:
    """Validate a user-added folder/drive for read-only Storage Advisor scanning."""
    cleaned = str(raw_path or "").strip().strip('"')
    if not cleaned:
        return False, None, "No folder path provided."
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")) or cleaned.startswith(("-", "/")):
        return False, None, "Invalid folder path."
    p = Path(cleaned)
    if ".." in p.parts or not os.path.isabs(cleaned) or not p.drive:
        return False, None, "Please select an existing local drive or folder path."
    if not p.exists() or not p.is_dir():
        return False, None, f"Folder does not exist: {cleaned}"
    if is_reparse_or_symlink(p) or not _has_no_reparse_ancestors(p):
        return False, None, "Symlinks and NTFS junctions are skipped for safety."
    if is_app_protected_path(p) or is_sensitive_browser_path(p):
        return False, None, "Application internal folders cannot be added."
    low = str(p).lower().rstrip("\\")
    for blocked in ("c:\\windows", "c:\\program files", "c:\\program files (x86)", "c:\\programdata"):
        if low == blocked or low.startswith(blocked + "\\"):
            return False, None, "System directories are managed via Installed Programs / Windows Settings."
    return True, p, None


def build_cache_folder_targets(
    local_app_data: Optional[Path] = None,
    temp_dir: Optional[Path] = None,
    user_profile: Optional[Path] = None,
) -> list[ScanTarget]:
    """Build exact allowlisted folder targets for grouped Caches & Temp suggestions."""
    lad = _resolve_local_appdata(local_app_data)
    home = _resolve_user_profile(user_profile)
    resolved_temp = temp_dir if temp_dir is not None else (lad / "Temp")

    targets: list[ScanTarget] = []
    seen: set[str] = set()

    def add_target(group_label: str, folder: Path) -> None:
        key = str(folder).lower()
        if key in seen or not folder.exists():
            return
        if is_reparse_or_symlink(folder) or not _has_no_reparse_ancestors(folder):
            return
        if is_sensitive_browser_path(folder):
            return
        seen.add(key)
        targets.append(ScanTarget(group_label, folder))

    add_target("User Temp Folder", resolved_temp)

    # Browser cache subfolders across Chromium profiles + Firefox profiles
    chromium_roots = [
        ("Chrome Cache", lad / "Google" / "Chrome" / "User Data"),
        ("Edge Cache", lad / "Microsoft" / "Edge" / "User Data"),
        ("Brave Cache", lad / "BraveSoftware" / "Brave-Browser" / "User Data"),
    ]
    for label, root_dir in chromium_roots:
        if not root_dir.exists() or is_reparse_or_symlink(root_dir):
            continue
        try:
            with os.scandir(root_dir) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    prof_name = entry.name
                    if prof_name != "Default" and not prof_name.startswith("Profile "):
                        continue
                    prof_path = Path(entry.path)
                    if is_reparse_or_symlink(prof_path):
                        continue
                    for sub_parts in CHROMIUM_CACHE_SUBDIRS:
                        if sub_parts == ("Cache",) and (prof_path / "Cache" / "Cache_Data").exists():
                            continue
                        add_target(label, prof_path.joinpath(*sub_parts))
        except OSError:
            pass

    for opera_name in ("Opera Stable", "Opera GX Stable"):
        base = lad / "Opera Software" / opera_name
        if base.exists() and not is_reparse_or_symlink(base):
            for sub_parts in CHROMIUM_CACHE_SUBDIRS:
                if sub_parts == ("Cache",) and (base / "Cache" / "Cache_Data").exists():
                    continue
                add_target("Opera Cache", base.joinpath(*sub_parts))

    ff_profiles = lad / "Mozilla" / "Firefox" / "Profiles"
    if ff_profiles.exists() and not is_reparse_or_symlink(ff_profiles):
        try:
            with os.scandir(ff_profiles) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    prof = Path(entry.path)
                    if is_reparse_or_symlink(prof):
                        continue
                    for sub in FIREFOX_CACHE_SUBDIRS:
                        add_target("Firefox Cache", prof / sub)
        except OSError:
            pass

    # GPU Shader & Crash Dumps & Developer Caches
    add_target("NVIDIA DXCache", lad / "NVIDIA" / "DXCache")
    add_target("NVIDIA GLCache", lad / "NVIDIA" / "GLCache")
    add_target("Direct3D Shader Cache", lad / "D3DSCache")
    add_target("Windows Crash Dumps", lad / "CrashDumps")
    add_target("pip Cache", lad / "pip" / "cache")
    add_target("uv Cache", lad / "uv" / "cache")
    add_target("npm Cache", lad / "npm-cache")
    add_target("NuGet Cache", home / ".nuget" / "packages")

    return targets


def _walk_directory_stats(
    root: Path,
    protected_roots: list[Path],
    now_ts: float,
    is_temp_dir: bool = False,
) -> dict[str, Any]:
    """Walk one allowlisted cache/temp root safely, counting files, total bytes, and >24h bytes."""
    file_count = 0
    total_bytes = 0
    old_bytes = 0
    recent_bytes = 0
    max_mtime = 0.0
    skipped_reparse = 0
    skipped_inaccessible = 0

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    try:
                        if (
                            is_reparse_or_symlink(entry_path)
                            or is_sensitive_browser_path(entry_path)
                            or is_app_protected_path(entry_path, protected_roots)
                        ):
                            skipped_reparse += 1
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.lower() in SKIP_WALK_DIR_NAMES:
                                continue
                            stack.append(entry_path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if is_shortcut_file(entry_path):
                            skipped_reparse += 1
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        skipped_inaccessible += 1
                        continue

                    sz = int(st.st_size)
                    mtime = float(st.st_mtime)
                    ctime = float(st.st_ctime)
                    file_count += 1
                    total_bytes += sz
                    if mtime > max_mtime:
                        max_mtime = mtime
                    if is_temp_dir:
                        is_old = ((now_ts - mtime) >= TEMP_MIN_AGE_SECONDS) and (
                            (now_ts - ctime) >= TEMP_MIN_AGE_SECONDS
                        )
                        if is_old:
                            old_bytes += sz
                        else:
                            recent_bytes += sz
        except OSError:
            skipped_inaccessible += 1

    return {
        "file_count": file_count,
        "total_bytes": total_bytes,
        "old_bytes": old_bytes,
        "recent_bytes": recent_bytes,
        "max_mtime": max_mtime,
        "skipped_reparse": skipped_reparse,
        "skipped_inaccessible": skipped_inaccessible,
    }


def _scan_grouped_caches(
    targets: list[ScanTarget],
    protected_roots: list[Path],
    now_ts: float,
    temp_dir: Path,
    dev_cache_min_bytes: int = DEFAULT_DEV_CACHE_MIN_BYTES,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], int, int]:
    """Aggregate cache folders into one summary row per cache group."""
    groups: dict[str, dict[str, Any]] = {}
    scanned_folders: list[dict[str, str]] = []
    skipped_reparse = 0
    skipped_inaccessible = 0

    for target in targets:
        if (
            not target.path.exists()
            or not _has_no_reparse_ancestors(target.path)
            or is_app_protected_path(target.path, protected_roots)
        ):
            skipped_reparse += 1
            continue

        is_temp_dir = target.category == "User Temp Folder" or target.path == temp_dir
        scanned_folders.append({"category": target.category, "path": str(target.path)})
        stats = _walk_directory_stats(
            target.path,
            protected_roots=protected_roots,
            now_ts=now_ts,
            is_temp_dir=is_temp_dir,
        )
        skipped_reparse += stats["skipped_reparse"]
        skipped_inaccessible += stats["skipped_inaccessible"]

        if stats["file_count"] == 0 and stats["total_bytes"] == 0:
            continue

        grp = groups.setdefault(
            target.category,
            {
                "name": target.category,
                "paths": [],
                "file_count": 0,
                "size_bytes": 0,
                "old_bytes": 0,
                "recent_bytes": 0,
                "max_mtime": 0.0,
                "is_temp": is_temp_dir,
            },
        )
        grp["paths"].append(target.path)
        grp["file_count"] += stats["file_count"]
        grp["size_bytes"] += stats["total_bytes"]
        grp["old_bytes"] += stats["old_bytes"]
        grp["recent_bytes"] += stats["recent_bytes"]
        if stats["max_mtime"] > grp["max_mtime"]:
            grp["max_mtime"] = stats["max_mtime"]

    suggestions: list[dict[str, Any]] = []
    for name, grp in groups.items():
        if name in ("pip Cache", "uv Cache", "npm Cache", "NuGet Cache") and grp["size_bytes"] < dev_cache_min_bytes:
            continue

        primary_path = grp["paths"][0]
        if len(grp["paths"]) > 1:
            # Open parent browser User Data / cache folder if all subpaths share browser root
            try:
                common = Path(os.path.commonpath([str(p) for p in grp["paths"]]))
                if common.exists():
                    primary_path = common
            except (ValueError, OSError):
                pass

        mtime_ts = grp["max_mtime"] or now_ts
        age_days = max(0.0, (now_ts - mtime_ts) / 86400.0)
        file_cnt = grp["file_count"]
        sub_count = len(grp["paths"])

        if grp["is_temp"]:
            reason = (
                f"{file_cnt:,} temp files ({_format_size_human(grp['old_bytes'])} >24h old · "
                f"{_format_size_human(grp['recent_bytes'])} <24h recent)"
            )
            confidence = "Safe cache"
        elif "Cache" in name:
            reason = (
                f"{file_cnt:,} cache files across {sub_count} folder"
                f"{'s' if sub_count != 1 else ''} · Apps rebuild cache if needed"
            )
            confidence = "Safe cache"
        else:
            reason = f"{file_cnt:,} files · Safe temporary files/dumps"
            confidence = "Safe cache"

        suggestions.append(
            {
                "id": _make_item_id("cache", str(primary_path)),
                "kind": "cache_folder",
                "category": "Caches & Temp",
                "name": name,
                "subtitle": f"{file_cnt:,} files",
                "path": str(primary_path),
                "explorer_target": str(primary_path),
                "open_is_dir": True,
                "size_bytes": grp["size_bytes"],
                "modified": datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M"),
                "mtime_ts": mtime_ts,
                "age_days": round(age_days, 1),
                "reason": reason,
                "confidence": confidence,
                "file_count": file_cnt,
                "publisher": "",
                "install_location": "",
                "temp_protected_recent": False,
                "action_type": "explorer",
                "is_temp_folder": grp["is_temp"],
                "cache_subpaths": [str(p) for p in grp["paths"]],
            }
        )

    return suggestions, scanned_folders, skipped_reparse, skipped_inaccessible


def _is_installer_candidate(path: Path, size_bytes: int, in_user_folder: bool) -> bool:
    ext = path.suffix.lower()
    if ext not in INSTALLER_EXTENSIONS:
        return False
    if ext in (".msi", ".msix", ".msixbundle", ".cab"):
        return True
    # For .exe files: suggest setup-named executables or executables >= 1 MB
    name_lower = path.name.lower()
    if any(tok in name_lower for tok in INSTALLER_HINT_TOKENS):
        return True
    return size_bytes >= (1 * 1024 * 1024 if in_user_folder else 5 * 1024 * 1024)


def _scan_user_files_and_installers(
    user_roots: list[tuple[str, Path, int, bool]],
    protected_roots: list[Path],
    now_ts: float,
    large_file_min_bytes: int = DEFAULT_LARGE_FILE_MIN_BYTES,
    archive_min_bytes: int = DEFAULT_ARCHIVE_MIN_BYTES,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], int, int, int]:
    """Scan Downloads, Desktop, Videos, Documents, Temp read-only for installers & large/old files."""
    items: list[dict[str, Any]] = []
    scanned_folders: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    skipped_reparse = 0
    skipped_inaccessible = 0
    temp_promoted_bytes = 0

    for loc_label, root_dir, max_depth, is_temp_root in user_roots:
        if (
            not root_dir.exists()
            or not _has_no_reparse_ancestors(root_dir)
            or is_app_protected_path(root_dir, protected_roots)
        ):
            skipped_reparse += 1
            continue

        scanned_folders.append({"category": loc_label, "path": str(root_dir)})
        stack: list[tuple[Path, int]] = [(root_dir, 0)]
        while stack:
            current, depth = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        entry_path = Path(entry.path)
                        try:
                            if (
                                is_reparse_or_symlink(entry_path)
                                or is_sensitive_browser_path(entry_path)
                                or is_app_protected_path(entry_path, protected_roots)
                            ):
                                skipped_reparse += 1
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if depth < max_depth and entry.name.lower() not in SKIP_WALK_DIR_NAMES:
                                    stack.append((entry_path, depth + 1))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if is_shortcut_file(entry_path):
                                skipped_reparse += 1
                                continue
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            skipped_inaccessible += 1
                            continue

                        norm_key = str(entry_path).lower()
                        if norm_key in seen_paths:
                            continue

                        sz = int(st.st_size)
                        mtime_ts = float(st.st_mtime)
                        ctime_ts = float(st.st_ctime)
                        ext = entry_path.suffix.lower()
                        age_days = max(0.0, (now_ts - mtime_ts) / 86400.0)
                        is_temp_recent = bool(
                            is_temp_root
                            and (
                                (now_ts - mtime_ts) < TEMP_MIN_AGE_SECONDS
                                or (now_ts - ctime_ts) < TEMP_MIN_AGE_SECONDS
                            )
                        )

                        is_installer = _is_installer_candidate(entry_path, sz, in_user_folder=(not is_temp_root))
                        is_archive = ext in ARCHIVE_AND_IMAGE_EXTENSIONS and sz >= archive_min_bytes
                        is_large = sz >= large_file_min_bytes

                        if not (is_installer or is_archive or is_large):
                            continue

                        seen_paths.add(norm_key)
                        if is_temp_root:
                            temp_promoted_bytes += sz

                        if is_installer:
                            category = "Installers"
                            kind = "installer"
                            if is_temp_recent:
                                confidence = "Caution (<24h)"
                                reason = f"Recent Temp installer ({_format_age_label(age_days)}) · Wait before deleting"
                            else:
                                confidence = "Review first"
                                reason = f"Setup file in {loc_label} · {_format_age_label(age_days)}"
                        else:
                            category = "Large & Old Files"
                            kind = "large_file"
                            kind_word = "Disk image / archive" if is_archive else "Large file"
                            if is_temp_recent:
                                confidence = "Caution (<24h)"
                                reason = f"{kind_word} in Temp (<24h created/modified)"
                            elif age_days >= 90:
                                confidence = "Review first"
                                reason = f"{kind_word} in {loc_label} · Untouched {_format_age_label(age_days)}"
                            else:
                                confidence = "Review first"
                                reason = f"{kind_word} in {loc_label} · {_format_age_label(age_days)}"

                        items.append(
                            {
                                "id": _make_item_id(kind, str(entry_path)),
                                "kind": kind,
                                "category": category,
                                "name": entry_path.name,
                                "subtitle": loc_label,
                                "path": str(entry_path),
                                "explorer_target": str(entry_path),
                                "open_is_dir": False,
                                "size_bytes": sz,
                                "modified": datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M"),
                                "mtime_ts": mtime_ts,
                                "age_days": round(age_days, 1),
                                "reason": reason,
                                "confidence": confidence,
                                "file_count": 1,
                                "publisher": "",
                                "install_location": "",
                                "temp_protected_recent": is_temp_recent,
                                "action_type": "explorer",
                                "in_temp_root": is_temp_root,
                            }
                        )
            except OSError:
                skipped_inaccessible += 1

    return items, scanned_folders, skipped_reparse, skipped_inaccessible, temp_promoted_bytes


def _parse_install_date(raw_date: str, now_ts: float) -> tuple[str, float, float]:
    clean = (raw_date or "").strip()
    if len(clean) == 8 and clean.isdigit():
        try:
            dt = datetime.strptime(clean, "%Y%m%d")
            ts = dt.timestamp()
            age_days = max(0.0, (now_ts - ts) / 86400.0)
            return dt.strftime("%Y-%m-%d"), ts, round(age_days, 1)
        except ValueError:
            pass
    return "Unknown", 0.0, 0.0


def _validate_install_location(raw_loc: str) -> str:
    txt = (raw_loc or "").strip().strip('"')
    if not txt or ".." in txt or "\x00" in txt or "\n" in txt or "\r" in txt:
        return ""
    try:
        p = Path(txt)
        if p.exists() and p.is_dir():
            return str(p)
    except OSError:
        pass
    return ""


def scan_installed_programs(now_ts: Optional[float] = None) -> list[dict[str, Any]]:
    """Read installed Windows programs without admin rights from HKCU/HKLM Uninstall registry keys."""
    now = time.time() if now_ts is None else now_ts
    roots = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    programs: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for hive, subkey_path in roots:
        try:
            with winreg.OpenKey(hive, subkey_path) as parent_key:
                num_subkeys = winreg.QueryInfoKey(parent_key)[0]
                for idx in range(num_subkeys):
                    try:
                        sub_name = winreg.EnumKey(parent_key, idx)
                        with winreg.OpenKey(parent_key, sub_name) as app_key:
                            def read_val(val_name: str, default: Any = "") -> Any:
                                try:
                                    v, _ = winreg.QueryValueEx(app_key, val_name)
                                    return v
                                except OSError:
                                    return default

                            if int(read_val("SystemComponent", 0) or 0) == 1:
                                continue
                            if str(read_val("ParentKeyName", "") or "").strip():
                                continue
                            display_name = str(read_val("DisplayName", "") or "").strip()
                            if not display_name:
                                continue

                            version = str(read_val("DisplayVersion", "") or "").strip()
                            publisher = str(read_val("Publisher", "") or "").strip()
                            dedup = f"{display_name.lower()}|{version.lower()}"
                            if dedup in seen_keys:
                                continue
                            seen_keys.add(dedup)

                            est_kb = int(read_val("EstimatedSize", 0) or 0)
                            size_bytes = max(0, est_kb) * 1024
                            install_date_str, mtime_ts, age_days = _parse_install_date(
                                str(read_val("InstallDate", "") or ""),
                                now,
                            )
                            install_loc = _validate_install_location(str(read_val("InstallLocation", "") or ""))
                            display_path = install_loc or (publisher if publisher else "Windows Apps & Features")
                            pub_part = f"{publisher} · " if publisher else ""
                            ver_part = f"v{version} · " if version else ""
                            size_note = "Reported size" if size_bytes > 0 else "Size not reported by Windows"

                            programs.append(
                                {
                                    "id": _make_item_id("app", f"{sub_name}:{dedup}"),
                                    "kind": "program",
                                    "category": "Installed Programs",
                                    "name": display_name,
                                    "subtitle": publisher or "Installed app",
                                    "path": display_path,
                                    "explorer_target": install_loc,
                                    "open_is_dir": True,
                                    "size_bytes": size_bytes,
                                    "modified": install_date_str,
                                    "mtime_ts": mtime_ts,
                                    "age_days": age_days,
                                    "reason": f"{pub_part}{ver_part}{size_note}",
                                    "confidence": "Program",
                                    "file_count": 1,
                                    "publisher": publisher,
                                    "version": version,
                                    "install_location": install_loc,
                                    "temp_protected_recent": False,
                                    "action_type": "apps_settings",
                                }
                            )
                    except (OSError, ValueError, TypeError):
                        continue
        except OSError:
            continue

    programs.sort(key=lambda p: (p["size_bytes"], p["name"].lower()), reverse=True)
    return programs


def run_storage_advisor_scan(
    *,
    local_app_data: Optional[Path] = None,
    user_profile: Optional[Path] = None,
    temp_dir: Optional[Path] = None,
    large_file_min_bytes: int = DEFAULT_LARGE_FILE_MIN_BYTES,
    archive_min_bytes: int = DEFAULT_ARCHIVE_MIN_BYTES,
    dev_cache_min_bytes: int = DEFAULT_DEV_CACHE_MIN_BYTES,
    custom_folders: Optional[Iterable[str | Path]] = None,
    programs_fn: Optional[Callable[[], list[dict[str, Any]]]] = None,
    recycle_bin_fn: Optional[Callable[[], dict[str, Any]]] = None,
    now_ts: Optional[float] = None,
    log_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Perform a fast, read-only multi-source Storage Advisor scan."""
    t0 = time.perf_counter()
    now = time.time() if now_ts is None else now_ts
    lad = _resolve_local_appdata(local_app_data)
    home = _resolve_user_profile(user_profile)
    resolved_temp = temp_dir if temp_dir is not None else (lad / "Temp")
    protected_roots = get_protected_app_roots()

    def kf(folder_name: str) -> Path:
        return (home / folder_name) if user_profile is not None else _resolve_known_user_folder(folder_name, home)

    user_roots: list[tuple[str, Path, int, bool]] = [
        ("Downloads", kf("Downloads"), 3, False),
        ("Desktop", kf("Desktop"), 2, False),
        ("Videos", kf("Videos"), 3, False),
        ("Documents", kf("Documents"), 3, False),
        ("User Temp", resolved_temp, 3, True),
    ]
    seen_root_keys = {str(r[1]).lower() for r in user_roots}
    for raw_custom in (custom_folders or ()):
        ok, cpath, _ = validate_custom_advisor_folder(str(raw_custom))
        if ok and cpath is not None and str(cpath).lower() not in seen_root_keys:
            seen_root_keys.add(str(cpath).lower())
            lbl = cpath.name or str(cpath).rstrip("\\")
            user_roots.append((f"Custom ({lbl})", cpath, 4, False))

    file_items, file_folders, rep_a, inacc_a, temp_promoted_bytes = _scan_user_files_and_installers(
        user_roots,
        protected_roots=protected_roots,
        now_ts=now,
        large_file_min_bytes=large_file_min_bytes,
        archive_min_bytes=archive_min_bytes,
    )

    cache_targets = build_cache_folder_targets(
        local_app_data=lad,
        temp_dir=resolved_temp,
        user_profile=home,
    )
    cache_items, cache_folders, rep_b, inacc_b = _scan_grouped_caches(
        cache_targets,
        protected_roots=protected_roots,
        now_ts=now,
        temp_dir=resolved_temp,
        dev_cache_min_bytes=dev_cache_min_bytes,
    )

    programs = (
        programs_fn() if programs_fn is not None else scan_installed_programs(now_ts=now)
    )
    rbin = recycle_bin_fn() if recycle_bin_fn is not None else query_recycle_bin_summary()

    all_items = [*file_items, *cache_items, *programs]
    all_items.sort(key=lambda x: x["size_bytes"], reverse=True)

    # Deduplicate scanned folder display
    folder_seen: set[str] = set()
    scanned_folders: list[dict[str, str]] = []
    for f in [*file_folders, *cache_folders]:
        fk = f"{f['category']}:{f['path'].lower()}"
        if fk not in folder_seen:
            folder_seen.add(fk)
            scanned_folders.append(f)

    summary = compute_advisor_summary(
        all_items,
        recycle_bin=rbin,
        temp_promoted_bytes=temp_promoted_bytes,
    )

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    append_cleaner_log(
        "ADVISOR_SCAN",
        (
            f"items={len(all_items)}, potential={_format_size_human(summary['reclaimable_total_bytes'])}, "
            f"programs={summary['programs_count']}, recycle_bin={_format_size_human(rbin['recycle_bin_size_bytes'])}, "
            f"ms={duration_ms}"
        ),
        log_path=log_path,
    )

    return {
        "mode": "Storage Advisor Ready (Read-Only)",
        "sandbox_mode": False,
        "scanned": True,
        "scan_duration_ms": duration_ms,
        "running_browsers": detect_running_browsers(),
        "running_installers": detect_running_installers(),
        "items": all_items,
        "scanned_folders": scanned_folders,
        "skipped_reparse": rep_a + rep_b,
        "skipped_inaccessible": inacc_a + inacc_b,
        "temp_promoted_bytes": temp_promoted_bytes,
        "recycle_bin": rbin,
        "summary": summary,
    }


def compute_advisor_summary(
    items: list[dict[str, Any]],
    recycle_bin: Optional[dict[str, Any]] = None,
    temp_promoted_bytes: int = 0,
) -> dict[str, Any]:
    """Compute per-category totals and deduplicated reclaimable space across advisor items."""
    cat_map: dict[str, dict[str, Any]] = {
        cat: {"category": cat, "count": 0, "bytes": 0}
        for cat in ADVISOR_CATEGORIES
        if cat != "All"
    }
    installers_bytes = 0
    large_files_bytes = 0
    caches_bytes = 0
    programs_bytes = 0

    for it in items:
        cat = str(it.get("category") or "Other")
        sz = int(it.get("size_bytes") or 0)
        entry = cat_map.setdefault(cat, {"category": cat, "count": 0, "bytes": 0})
        entry["count"] += 1
        entry["bytes"] += sz
        if cat == "Installers":
            installers_bytes += sz
        elif cat == "Large & Old Files":
            large_files_bytes += sz
        elif cat == "Caches & Temp":
            caches_bytes += sz
        elif cat == "Installed Programs":
            programs_bytes += sz

    rbin_bytes = int((recycle_bin or {}).get("recycle_bin_size_bytes") or 0)
    rbin_count = int((recycle_bin or {}).get("recycle_bin_count") or 0)

    # Avoid double-counting Temp files shown individually as Installers/Large Files and also inside User Temp Folder
    has_temp_folder = any(it.get("is_temp_folder") for it in items)
    overlap = max(0, int(temp_promoted_bytes)) if has_temp_folder else 0
    files_and_caches_bytes = max(0, installers_bytes + large_files_bytes + caches_bytes - overlap)
    reclaimable_total_bytes = files_and_caches_bytes + rbin_bytes

    category_totals = [
        {"category": "All", "count": len(items), "bytes": sum(it["size_bytes"] for it in items)},
        *[cat_map[c] for c in ADVISOR_CATEGORIES if c != "All" and c in cat_map],
    ]

    return {
        "total_items": len(items),
        "installers_count": cat_map["Installers"]["count"],
        "installers_bytes": installers_bytes,
        "large_files_count": cat_map["Large & Old Files"]["count"],
        "large_files_bytes": large_files_bytes,
        "caches_count": cat_map["Caches & Temp"]["count"],
        "caches_bytes": caches_bytes,
        "programs_count": cat_map["Installed Programs"]["count"],
        "programs_bytes": programs_bytes,
        "recycle_bin_count": rbin_count,
        "recycle_bin_bytes": rbin_bytes,
        "files_and_caches_bytes": files_and_caches_bytes,
        "reclaimable_total_bytes": reclaimable_total_bytes,
        "category_totals": category_totals,
    }


def query_advisor_items(
    items: list[dict[str, Any]],
    *,
    category: str = "All",
    search: str = "",
    min_age_days: float = 0,
    min_size_mb: float = 0,
    sort_by: str = "size_desc",
    dismissed_ids: Optional[set[str]] = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """Filter, sort, and paginate advisor suggestions for instant interactive UI updates."""
    dismissed = dismissed_ids or set()
    active_items = [it for it in items if it.get("id") not in dismissed]

    filtered = active_items
    if category and category != "All":
        filtered = [it for it in filtered if it.get("category") == category]

    q = (search or "").strip().lower()
    if q:
        filtered = [
            it
            for it in filtered
            if q in str(it.get("name") or "").lower()
            or q in str(it.get("path") or "").lower()
            or q in str(it.get("reason") or "").lower()
            or q in str(it.get("publisher") or "").lower()
        ]

    min_age = float(min_age_days or 0)
    if min_age > 0:
        filtered = [it for it in filtered if float(it.get("age_days") or 0) >= min_age]

    min_bytes = int(float(min_size_mb or 0) * 1024 * 1024)
    if min_bytes > 0:
        filtered = [it for it in filtered if int(it.get("size_bytes") or 0) >= min_bytes]

    sorted_items = list(filtered)
    if sort_by == "age_desc":
        sorted_items.sort(key=lambda x: (float(x.get("age_days") or 0), int(x.get("size_bytes") or 0)), reverse=True)
    elif sort_by == "age_asc":
        sorted_items.sort(key=lambda x: (float(x.get("age_days") or 0), -int(x.get("size_bytes") or 0)))
    elif sort_by == "name_asc":
        sorted_items.sort(key=lambda x: str(x.get("name") or "").lower())
    else:
        sorted_items.sort(key=lambda x: int(x.get("size_bytes") or 0), reverse=True)

    total_matching = len(sorted_items)
    total_matching_bytes = sum(int(it.get("size_bytes") or 0) for it in sorted_items)
    safe_page_size = max(1, int(page_size))
    total_pages = max(1, math.ceil(total_matching / safe_page_size))
    safe_page = min(max(1, int(page)), total_pages)
    start = (safe_page - 1) * safe_page_size
    end = start + safe_page_size

    return {
        "items": sorted_items[start:end],
        "page": safe_page,
        "page_size": safe_page_size,
        "total_pages": total_pages,
        "total_matching": total_matching,
        "total_matching_bytes": total_matching_bytes,
        "dismissed_count": len(items) - len(active_items),
    }


def prune_missing_advisor_items(
    scan_result: dict[str, Any],
    *,
    deep_recount_caches: bool = False,
    sandbox_mode: bool = False,
    now_ts: Optional[float] = None,
) -> int:
    """Remove deleted files/folders (and optionally recount caches/programs) in-place; return removed item count."""
    if not scan_result or not scan_result.get("scanned"):
        return 0

    now = time.time() if now_ts is None else now_ts
    old_items = list(scan_result.get("items") or [])
    remaining: list[dict[str, Any]] = []
    removed_count = 0
    temp_promoted_bytes = int(scan_result.get("temp_promoted_bytes") or 0)
    protected_roots = get_protected_app_roots() if deep_recount_caches else []

    refreshed_programs_by_id: Optional[dict[str, dict[str, Any]]] = None
    if deep_recount_caches and not sandbox_mode:
        fresh_progs = scan_installed_programs(now_ts=now)
        refreshed_programs_by_id = {p["id"]: p for p in fresh_progs}

    for item in old_items:
        kind = str(item.get("kind") or "")
        raw_path = str(item.get("path") or "")

        if kind in ("installer", "large_file"):
            try:
                still_there = bool(raw_path) and Path(raw_path).exists()
            except OSError:
                still_there = False
            if not still_there:
                removed_count += 1
                if item.get("in_temp_root"):
                    temp_promoted_bytes = max(0, temp_promoted_bytes - int(item.get("size_bytes") or 0))
                continue
            remaining.append(item)
            continue

        if kind == "cache_folder":
            try:
                root_exists = bool(raw_path) and Path(raw_path).exists()
            except OSError:
                root_exists = False
            if not root_exists:
                removed_count += 1
                continue

            if deep_recount_caches:
                subpaths = [Path(p) for p in (item.get("cache_subpaths") or [raw_path])]
                total_cnt = 0
                total_bytes = 0
                old_bytes = 0
                recent_bytes = 0
                max_mtime = 0.0
                active_subs = 0
                is_temp_dir = bool(item.get("is_temp_folder"))

                for sub in subpaths:
                    if not sub.exists() or is_app_protected_path(sub, protected_roots):
                        continue
                    active_subs += 1
                    st = _walk_directory_stats(
                        sub,
                        protected_roots=protected_roots,
                        now_ts=now,
                        is_temp_dir=is_temp_dir,
                    )
                    total_cnt += st["file_count"]
                    total_bytes += st["total_bytes"]
                    old_bytes += st["old_bytes"]
                    recent_bytes += st["recent_bytes"]
                    if st["max_mtime"] > max_mtime:
                        max_mtime = st["max_mtime"]

                if total_cnt == 0 and total_bytes == 0:
                    removed_count += 1
                    continue

                item = dict(item)
                eff_mtime = max_mtime or float(item.get("mtime_ts") or now)
                item["size_bytes"] = total_bytes
                item["file_count"] = total_cnt
                item["subtitle"] = f"{total_cnt:,} files"
                item["mtime_ts"] = eff_mtime
                item["modified"] = datetime.fromtimestamp(eff_mtime).strftime("%Y-%m-%d %H:%M")
                item["age_days"] = round(max(0.0, (now - eff_mtime) / 86400.0), 1)
                if is_temp_dir:
                    item["reason"] = (
                        f"{total_cnt:,} temp files ({_format_size_human(old_bytes)} >24h old · "
                        f"{_format_size_human(recent_bytes)} <24h recent)"
                    )
                elif "Cache" in str(item.get("name") or ""):
                    item["reason"] = (
                        f"{total_cnt:,} cache files across {max(1, active_subs)} folder"
                        f"{'s' if active_subs != 1 else ''} · Apps rebuild cache if needed"
                    )
                else:
                    item["reason"] = f"{total_cnt:,} files · Safe temporary files/dumps"

            remaining.append(item)
            continue

        if kind == "program":
            if refreshed_programs_by_id is not None:
                fresh_prog = refreshed_programs_by_id.get(item["id"])
                if fresh_prog is None:
                    removed_count += 1
                    continue
                remaining.append(fresh_prog)
                continue
            install_loc = str(item.get("install_location") or "")
            if install_loc and not Path(install_loc).exists():
                item = dict(item)
                item["install_location"] = ""
                item["explorer_target"] = ""
                item["path"] = item.get("publisher") or "Windows Apps & Features"
            remaining.append(item)
            continue

        remaining.append(item)

    if refreshed_programs_by_id is not None:
        existing_ids = {it["id"] for it in remaining if it.get("kind") == "program"}
        for pid, fresh_prog in refreshed_programs_by_id.items():
            if pid not in existing_ids:
                remaining.append(fresh_prog)

    if deep_recount_caches and not sandbox_mode:
        scan_result["recycle_bin"] = query_recycle_bin_summary()

    scan_result["temp_promoted_bytes"] = temp_promoted_bytes
    scan_result["items"] = remaining
    scan_result["summary"] = compute_advisor_summary(
        remaining,
        recycle_bin=scan_result.get("recycle_bin"),
        temp_promoted_bytes=temp_promoted_bytes,
    )
    return removed_count


def open_path_in_explorer(
    raw_path: str,
    *,
    sandbox_mode: bool = False,
    log_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Validate an existing file or folder path and reveal/open it in Windows File Explorer."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return {"ok": False, "error": "No path provided."}
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")) or cleaned.startswith(("-", "/")):
        return {"ok": False, "error": "Invalid path characters."}

    p = Path(cleaned)
    if ".." in p.parts:
        return {"ok": False, "error": "Path traversal ('..') is not allowed."}
    if not os.path.isabs(cleaned) or not p.drive:
        return {"ok": False, "error": "Only full Windows paths can be opened."}
    if not p.exists():
        return {"ok": False, "missing": True, "error": f"Path no longer exists: {cleaned}"}

    norm = os.path.normpath(cleaned)
    is_dir = p.is_dir()
    args = ["explorer.exe", norm] if is_dir else ["explorer.exe", f"/select,{norm}"]
    mode = "folder" if is_dir else "select"

    if sandbox_mode:
        append_cleaner_log("EXPLORER_SANDBOX", f"{mode} -> {norm}", log_path=log_path)
        return {
            "ok": True,
            "sandbox_simulated": True,
            "mode": mode,
            "path": norm,
            "command": args,
        }

    try:
        subprocess.Popen(args)
        append_cleaner_log("OPEN_EXPLORER", f"{mode} -> {norm}", log_path=log_path)
        return {"ok": True, "sandbox_simulated": False, "mode": mode, "path": norm}
    except OSError as exc:
        append_cleaner_log("OPEN_EXPLORER_FAILED", f"{norm} ({exc})", log_path=log_path)
        return {"ok": False, "error": f"Could not open Explorer: {exc}"}


def open_windows_settings(
    target_key: str,
    *,
    sandbox_mode: bool = False,
    log_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Open an allowlisted Windows Settings page or Recycle Bin folder."""
    key = str(target_key or "").strip().lower()
    if key not in ALLOWED_SETTINGS_SHORTCUTS:
        return {"ok": False, "error": f"Unsupported shortcut: {target_key}"}
    uri = ALLOWED_SETTINGS_SHORTCUTS[key]

    if sandbox_mode:
        append_cleaner_log("SHORTCUT_SANDBOX", f"{key} -> {uri}", log_path=log_path)
        return {"ok": True, "sandbox_simulated": True, "target": key, "uri": uri}

    try:
        if key == "recycle_bin":
            subprocess.Popen(["explorer.exe", uri])
        else:
            os.startfile(uri)  # type: ignore[attr-defined]
        append_cleaner_log("OPEN_SHORTCUT", f"{key} -> {uri}", log_path=log_path)
        return {"ok": True, "sandbox_simulated": False, "target": key, "uri": uri}
    except OSError as exc:
        append_cleaner_log("OPEN_SHORTCUT_FAILED", f"{key} ({exc})", log_path=log_path)
        return {"ok": False, "error": f"Could not open Windows {key}: {exc}"}


def _set_file_created_and_modified(path: Path, ts: float) -> None:
    """Set both Windows NTFS creation time and last-write time on sandbox dummy files."""
    os.utime(path, (ts, ts))
    if os.name != "nt":
        return
    win_ticks = int((ts + 11644473600.0) * 10_000_000)
    ft = wintypes.FILETIME(win_ticks & 0xFFFFFFFF, (win_ticks >> 32) & 0xFFFFFFFF)
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = wintypes.HANDLE
    long_p = "\\\\?\\" + os.path.abspath(str(path))
    h = kernel32.CreateFileW(long_p, 0x40000000, 0x3, None, 3, 0x80, None)
    if h != wintypes.HANDLE(-1).value:
        try:
            kernel32.SetFileTime(h, ctypes.byref(ft), ctypes.byref(ft), ctypes.byref(ft))
        finally:
            kernel32.CloseHandle(h)


class SandboxCleanerBackend:
    """Isolated dummy folder & mocked Windows data backend for safe Storage Advisor testing."""

    def __init__(self, sandbox_root: Path) -> None:
        self.root = sandbox_root
        self.lad_dir = self.root / "LocalAppData"
        self.profile_dir = self.root / "UserProfile"
        self.temp_dir = self.lad_dir / "Temp"
        self.cache_dir = self.lad_dir / "Google" / "Chrome" / "User Data" / "Default" / "Cache" / "Cache_Data"
        self.downloads_dir = self.profile_dir / "Downloads"
        self.desktop_dir = self.profile_dir / "Desktop"
        self.log_path = self.root / "cleaner_sandbox.log"
        self._seed_if_empty()

    def _seed_if_empty(self) -> None:
        for d in (self.temp_dir, self.cache_dir, self.downloads_dir, self.desktop_dir):
            d.mkdir(parents=True, exist_ok=True)

        now = time.time()
        old_45d = now - (45 * 86400)
        old_120d = now - (120 * 86400)

        old_installer = self.downloads_dir / "OldAppSetup_v2.1.exe"
        if not old_installer.exists():
            old_installer.write_bytes(b"M" * (2 * 1024 * 1024))
            _set_file_created_and_modified(old_installer, old_45d)

        recent_temp_installer = self.temp_dir / "RecentSetup_tmp.msi"
        if not recent_temp_installer.exists():
            recent_temp_installer.write_bytes(b"R" * (512 * 1024))

        large_iso = self.downloads_dir / "linux_backup_archive.iso"
        if not large_iso.exists():
            large_iso.write_bytes(b"I" * (6 * 1024 * 1024))
            _set_file_created_and_modified(large_iso, old_120d)

        old_tmp = self.temp_dir / "dummy_shader_cache.tmp"
        if not old_tmp.exists():
            old_tmp.write_bytes(b"S" * 64_000)
            _set_file_created_and_modified(old_tmp, old_45d)

        c1 = self.cache_dir / "f_dummy_001"
        if not c1.exists():
            c1.write_bytes(b"C" * 131_072)
            _set_file_created_and_modified(c1, old_45d)

        c2 = self.cache_dir / "f_dummy_002"
        if not c2.exists():
            c2.write_bytes(b"D" * 65_536)

    def scan(
        self,
        large_file_min_bytes: Optional[int] = None,
        custom_folders: Optional[Iterable[str | Path]] = None,
    ) -> dict[str, Any]:
        dummy_programs = [
            {
                "id": _make_item_id("app", "sandbox_game"),
                "kind": "program",
                "category": "Installed Programs",
                "name": "Sample Game Studio 2024",
                "subtitle": "Sandbox Publisher",
                "path": str(self.profile_dir),
                "explorer_target": str(self.profile_dir),
                "open_is_dir": True,
                "size_bytes": 4_200_000_000,
                "modified": "2025-08-15",
                "mtime_ts": time.time() - (120 * 86400),
                "age_days": 120.0,
                "reason": "Sandbox Publisher · v2.4 · Reported size",
                "confidence": "Program",
                "file_count": 1,
                "publisher": "Sandbox Publisher",
                "version": "2.4",
                "install_location": str(self.profile_dir),
                "temp_protected_recent": False,
                "action_type": "apps_settings",
            },
            {
                "id": _make_item_id("app", "sandbox_editor"),
                "kind": "program",
                "category": "Installed Programs",
                "name": "Sandbox Video Editor",
                "subtitle": "Example Tools",
                "path": "Example Tools",
                "explorer_target": "",
                "open_is_dir": True,
                "size_bytes": 680_000_000,
                "modified": "2026-01-10",
                "mtime_ts": time.time() - (20 * 86400),
                "age_days": 20.0,
                "reason": "Example Tools · v1.0 · Reported size",
                "confidence": "Program",
                "file_count": 1,
                "publisher": "Example Tools",
                "version": "1.0",
                "install_location": "",
                "temp_protected_recent": False,
                "action_type": "apps_settings",
            },
        ]
        mock_rbin = {
            "recycle_bin_count": 4,
            "recycle_bin_size_bytes": 245 * 1024 * 1024,
            "recycle_bin_size_mb": 245.0,
        }
        eff_large = (
            large_file_min_bytes
            if (large_file_min_bytes is not None and large_file_min_bytes != DEFAULT_LARGE_FILE_MIN_BYTES)
            else 4 * 1024 * 1024
        )
        res = run_storage_advisor_scan(
            local_app_data=self.lad_dir,
            user_profile=self.profile_dir,
            temp_dir=self.temp_dir,
            large_file_min_bytes=eff_large,
            archive_min_bytes=min(eff_large, 4 * 1024 * 1024),
            dev_cache_min_bytes=1,
            custom_folders=custom_folders,
            programs_fn=lambda: dummy_programs,
            recycle_bin_fn=lambda: mock_rbin,
            log_path=self.log_path,
        )
        res["mode"] = "Storage Advisor · Sandbox Test Mode (Read-Only)"
        res["sandbox_mode"] = True
        res["running_browsers"] = []
        res["running_installers"] = []
        return res
