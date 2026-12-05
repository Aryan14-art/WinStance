"""Safe read-only cleaner scanner for Stage 4 (User Temp, Browser Caches, and Recycle Bin)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import time
from typing import Any, Iterable, Optional

import psutil

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
CREATE_NO_WINDOW = 0x08000000
DEFAULT_PAGE_SIZE = 100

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

FORBIDDEN_USER_DIRS = {
    "documents",
    "downloads",
    "desktop",
    "pictures",
    "videos",
    "music",
}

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

BROWSER_PROCESS_MAP = {
    "chrome.exe": "Google Chrome",
    "msedge.exe": "Microsoft Edge",
    "brave.exe": "Brave",
    "firefox.exe": "Firefox",
    "opera.exe": "Opera",
    "vivaldi.exe": "Vivaldi",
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


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or NTFS junction / reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def is_shortcut_file(path: Path) -> bool:
    """Return True for Windows shortcut files (.lnk, .url)."""
    return path.suffix.lower() in SHORTCUT_EXTENSIONS


def is_forbidden_path(path: Path) -> bool:
    """Ensure sensitive user folders, passwords, cookies, history, and site storage are never scanned."""
    lower_name = path.name.lower()
    if lower_name in FORBIDDEN_FILENAMES:
        return True
    parts_lower = {p.lower() for p in path.parts}
    if parts_lower & FORBIDDEN_BROWSER_DIRS:
        return True
    if parts_lower & FORBIDDEN_USER_DIRS:
        if "appdata" not in parts_lower:
            return True
    return False


def detect_running_browsers() -> list[str]:
    """Return sorted friendly names of browsers currently running."""
    running: set[str] = set()
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name in BROWSER_PROCESS_MAP:
                running.add(BROWSER_PROCESS_MAP[name])
    except Exception:
        pass
    return sorted(running)


def build_default_scan_targets(
    local_app_data: Optional[Path] = None,
    temp_dir: Optional[Path] = None,
) -> list[ScanTarget]:
    """Build the strictly allowlisted list of User Temp and Browser Cache directories."""
    lad = local_app_data or Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    tmp = temp_dir or Path(os.environ.get("TEMP") or (lad / "Temp"))

    targets: list[ScanTarget] = []
    seen_resolved: set[str] = set()

    def add_target(category: str, candidate: Path) -> None:
        if not candidate.exists() or is_reparse_or_symlink(candidate) or is_forbidden_path(candidate):
            return
        try:
            if not candidate.is_dir():
                return
            key = os.path.normcase(str(candidate.resolve()))
        except OSError:
            return
        if key in seen_resolved:
            return
        seen_resolved.add(key)
        targets.append(ScanTarget(category=category, path=candidate))

    # 1. User Temp
    add_target("User Temp", tmp)
    add_target("User Temp", lad / "Temp")

    # 2. Chromium-family browser cache directories ONLY (never Cookies, Login Data, History, or Site Storage)
    chromium_roots = [
        ("Edge Cache", lad / "Microsoft" / "Edge" / "User Data"),
        ("Chrome Cache", lad / "Google" / "Chrome" / "User Data"),
        ("Brave Cache", lad / "BraveSoftware" / "Brave-Browser" / "User Data"),
        ("Vivaldi Cache", lad / "Vivaldi" / "User Data"),
    ]
    for category, user_data in chromium_roots:
        if not user_data.exists() or is_reparse_or_symlink(user_data):
            continue
        try:
            with os.scandir(user_data) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    name = entry.name
                    if name != "Default" and not name.startswith("Profile "):
                        continue
                    profile_dir = Path(entry.path)
                    if is_reparse_or_symlink(profile_dir):
                        continue
                    for sub_parts in CHROMIUM_CACHE_SUBDIRS:
                        if sub_parts == ("Cache",) and (profile_dir / "Cache" / "Cache_Data").exists():
                            continue
                        add_target(category, profile_dir.joinpath(*sub_parts))
        except OSError:
            continue

    # Opera / Opera GX cache directories
    roaming = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    for opera_name in ("Opera Stable", "Opera GX Stable"):
        for base in (lad / "Opera Software" / opera_name, roaming / "Opera Software" / opera_name):
            if not base.exists() or is_reparse_or_symlink(base):
                continue
            for sub_parts in CHROMIUM_CACHE_SUBDIRS:
                if sub_parts == ("Cache",) and (base / "Cache" / "Cache_Data").exists():
                    continue
                add_target("Opera Cache", base.joinpath(*sub_parts))

    # 3. Firefox cache2 / startupCache ONLY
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

    return targets


def _make_item_id(path_str: str) -> str:
    return hashlib.sha1(path_str.encode("utf-8", errors="ignore")).hexdigest()[:16]


def scan_targets(
    targets: Iterable[ScanTarget],
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Scan allowlisted directories read-only, returning all items and per-category totals."""
    target_list = list(targets)
    now = time.time() if now_ts is None else now_ts
    items: list[dict[str, Any]] = []
    category_map: dict[str, dict[str, Any]] = {}
    scanned_folders: list[dict[str, str]] = []
    total_files = 0
    total_bytes = 0
    skipped_reparse = 0
    skipped_inaccessible = 0

    for target in target_list:
        if not target.path.exists() or is_reparse_or_symlink(target.path) or is_forbidden_path(target.path):
            skipped_reparse += 1
            continue

        scanned_folders.append({"category": target.category, "path": str(target.path)})
        stack: list[Path] = [target.path]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        entry_path = Path(entry.path)
                        try:
                            if is_reparse_or_symlink(entry_path) or is_forbidden_path(entry_path):
                                skipped_reparse += 1
                                continue
                            if entry.is_dir(follow_symlinks=False):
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

                        size_bytes = int(st.st_size)
                        mtime_ts = float(st.st_mtime)
                        total_files += 1
                        total_bytes += size_bytes

                        cat_entry = category_map.setdefault(
                            target.category, {"category": target.category, "count": 0, "bytes": 0}
                        )
                        cat_entry["count"] += 1
                        cat_entry["bytes"] += size_bytes

                        items.append(
                            {
                                "id": _make_item_id(entry.path),
                                "category": target.category,
                                "path": entry.path,
                                "size_bytes": size_bytes,
                                "modified": datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M"),
                                "mtime_ts": mtime_ts,
                                "older_than_24h": (now - mtime_ts) >= 86400.0,
                            }
                        )
            except OSError:
                skipped_inaccessible += 1

    items.sort(key=lambda x: x["size_bytes"], reverse=True)
    cat_list = sorted(category_map.values(), key=lambda c: c["bytes"], reverse=True)
    category_totals = [{"category": "All", "count": total_files, "bytes": total_bytes}, *cat_list]

    return {
        "items": items,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "category_totals": category_totals,
        "scanned_folders": scanned_folders,
        "skipped_reparse": skipped_reparse,
        "skipped_inaccessible": skipped_inaccessible,
    }


def paginate_items(
    items: list[dict[str, Any]],
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    category: str = "All",
    older_than_24h: bool = False,
) -> dict[str, Any]:
    """Filter scanned items by category/age and return a single page for review."""
    filtered = items
    if category and category != "All":
        filtered = [it for it in filtered if it["category"] == category]
    if older_than_24h:
        filtered = [it for it in filtered if it["older_than_24h"]]

    total_matching = len(filtered)
    total_matching_bytes = sum(it["size_bytes"] for it in filtered)
    safe_page_size = max(1, int(page_size))
    total_pages = max(1, math.ceil(total_matching / safe_page_size))
    safe_page = min(max(1, int(page)), total_pages)
    start = (safe_page - 1) * safe_page_size
    end = start + safe_page_size

    return {
        "items": filtered[start:end],
        "page": safe_page,
        "page_size": safe_page_size,
        "total_pages": total_pages,
        "total_matching": total_matching,
        "total_matching_bytes": total_matching_bytes,
    }


def _clean_bidi_marks(text: str) -> str:
    return text.replace("\u200e", "").replace("\u200f", "").strip()


def list_recycle_bin() -> dict[str, Any]:
    """Read Recycle Bin items and totals read-only via Windows Shell without modifying anything."""
    total_count = 0
    total_size_bytes = 0
    try:
        shell32 = ctypes.windll.shell32
        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
        if shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            total_count = max(0, int(info.i64NumItems))
            total_size_bytes = max(0, int(info.i64Size))
    except Exception:
        pass

    ps_script = (
        "$s = New-Object -ComObject Shell.Application; "
        "$rb = $s.NameSpace(10); "
        "$out = @(); "
        "if ($rb) { "
        "  foreach ($it in @($rb.Items()) | Select-Object -First 250) { "
        "    $orig = $rb.GetDetailsOf($it, 1); "
        "    $delDate = $rb.GetDetailsOf($it, 2); "
        "    $sz = 0; try { $sz = [int64]$it.Size } catch {}; "
        "    $fullOrig = if ($orig) { Join-Path $orig $it.Name } else { $it.Name }; "
        "    $out += [PSCustomObject]@{ name = $it.Name; original_path = $fullOrig; size_bytes = $sz; deleted_at = $delDate } "
        "  } "
        "} "
        "$out | ConvertTo-Json -Compress"
    )
    bin_items: list[dict[str, Any]] = []
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw = json.loads(proc.stdout.strip())
            rows = raw if isinstance(raw, list) else [raw]
            for row in rows:
                if not isinstance(row, dict):
                    continue
                bin_items.append(
                    {
                        "name": str(row.get("name") or "Unknown"),
                        "original_path": str(row.get("original_path") or ""),
                        "size_bytes": max(0, int(row.get("size_bytes") or 0)),
                        "deleted_at": _clean_bidi_marks(str(row.get("deleted_at") or "")),
                    }
                )
    except Exception:
        pass

    if total_count == 0 and bin_items:
        total_count = len(bin_items)
    if total_size_bytes == 0 and bin_items:
        total_size_bytes = sum(i["size_bytes"] for i in bin_items)

    return {
        "recycle_bin_count": total_count,
        "recycle_bin_size_bytes": total_size_bytes,
        "recycle_bin_size_mb": round(total_size_bytes / (1024 * 1024), 1),
        "recycle_bin_items": bin_items,
    }


def scan_cleaner(targets: Optional[list[ScanTarget]] = None) -> dict[str, Any]:
    """Perform a full Stage 4 read-only scan across User Temp, Browser Caches, and Recycle Bin."""
    resolved_targets = build_default_scan_targets() if targets is None else targets
    file_scan = scan_targets(resolved_targets)
    bin_info = list_recycle_bin()
    running_browsers = detect_running_browsers()

    return {
        "mode": "Stage 4 · Scan Only (Deletion disabled)",
        "deletion_enabled": False,
        "scanned": True,
        "running_browsers": running_browsers,
        **file_scan,
        **bin_info,
    }
