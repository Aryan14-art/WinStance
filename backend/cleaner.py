"""Cleaner scanner and safe deletion engine (Stages 4-5: Temp, Browser Caches, Recycle Bin)."""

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
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Optional

import winreg

import psutil

from backend.config import get_data_dir, get_resource_dir

ole32 = ctypes.windll.ole32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
FILE_ATTRIBUTE_NORMAL = 0x00000080
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
ERROR_SHARING_VIOLATION = 32
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
CREATE_NO_WINDOW = 0x08000000
DEFAULT_PAGE_SIZE = 100
CLEANER_BATCH_SIZE = 250
TEMP_MIN_AGE_SECONDS = 86400.0  # 24 hours (created AND modified must both exceed 24h)

DRIVE_FIXED = 3

# Win32 COM IFileOperation / IFileOperationProgressSink constants
S_OK = 0
E_NOINTERFACE = -2147467262  # 0x80004002
E_ABORT = -2147467260        # 0x80004004
CLSCTX_INPROC_SERVER = 0x1
CLSCTX_LOCAL_SERVER = 0x4
COINIT_APARTMENTTHREADED = 0x2
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOFX_RECYCLEONDELETE = 0x00080000
FOFX_EARLYFAILURE = 0x01000000
FOFX_ADDUNDORECORD = 0x20000000
TSF_DELETE_RECYCLE_IF_POSSIBLE = 0x0080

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

INSTALLER_EXACT_EXES = {
    "msiexec.exe",
    "winget.exe",
    "wusa.exe",
    "setup.exe",
    "setup.tmp",
    "unins000.exe",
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
    """Return the path to the local cleaner action log."""
    path = log_path or (get_data_dir() / "cleaner.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def append_cleaner_log(action: str, detail: str, log_path: Optional[Path] = None) -> None:
    """Append a timestamped audit line to cleaner.log."""
    target = get_cleaner_log_path(log_path)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {action}: {detail}\n"
    try:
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


def is_shortcut_file(path: Path) -> bool:
    """Return True for Windows shortcut files (.lnk, .url)."""
    return path.suffix.lower() in SHORTCUT_EXTENSIONS


def get_protected_app_roots() -> list[Path]:
    """Return resolved directories belonging to Laptop Manager that the cleaner must never touch."""
    roots: list[Path] = []
    candidates: list[Path] = [get_data_dir()]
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
    """Return True if path is inside the app, its data/webview dir, or a PyInstaller _MEI* temp dir."""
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


def is_forbidden_path(path: Path) -> bool:
    """Ensure sensitive user folders, passwords, cookies, history, and site storage are never touched."""
    lower_name = path.name.lower()
    if lower_name in FORBIDDEN_FILENAMES:
        return True
    parts_lower = {p.lower() for p in path.parts}
    if parts_lower & FORBIDDEN_BROWSER_DIRS:
        return True
    if parts_lower & FORBIDDEN_USER_DIRS:
        if "test_sandbox" not in parts_lower:
            return True
    return False


def _to_win32_long_path(path: Path) -> str:
    """Convert path to a Win32 \\\\?\\ extended path for APIs supporting long paths."""
    raw = os.path.abspath(str(path))
    if raw.startswith("\\\\?\\"):
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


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


def _probe_file_in_use(path: Path) -> tuple[bool, Optional[int]]:
    """Probe exclusive access using long-path-safe CreateFileW; skip if in use OR status unknown."""
    kernel32.CreateFileW.restype = wintypes.HANDLE
    long_p = _to_win32_long_path(path)
    handle = kernel32.CreateFileW(
        long_p,
        GENERIC_READ,
        0,  # exclusive check: fails with ERROR_SHARING_VIOLATION if open anywhere
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        err = int(kernel32.GetLastError())
        return True, (err if err != 0 else -1)
    kernel32.CloseHandle(handle)
    return False, None


def is_file_in_use(path: Path) -> bool:
    """Return True if file is open elsewhere OR in-use status cannot be determined."""
    blocked, _ = _probe_file_in_use(path)
    return blocked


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


def detect_running_installers() -> list[str]:
    """Return sorted executable names of running installer or setup processes."""
    found: set[str] = set()
    try:
        for proc in psutil.process_iter(["name"]):
            raw_name = proc.info.get("name") or ""
            low = raw_name.lower()
            if not low:
                continue
            if (
                low in INSTALLER_EXACT_EXES
                or (low.endswith(".exe") and ("setup" in low or "installer" in low or low.startswith("unins")))
            ):
                found.add(raw_name)
    except Exception:
        pass
    return sorted(found)


def build_default_scan_targets(
    local_app_data: Optional[Path] = None,
    temp_dir: Optional[Path] = None,
) -> list[ScanTarget]:
    """Build the strictly allowlisted list of %LOCALAPPDATA%\\Temp and Browser Cache directories."""
    lad = local_app_data or Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    # Always ignore os.environ['TEMP'] so redirected TEMP can never expose arbitrary drives/folders
    tmp = temp_dir if temp_dir is not None else (lad / "Temp")

    targets: list[ScanTarget] = []
    seen_resolved: set[str] = set()
    protected_roots = get_protected_app_roots()

    def add_target(category: str, candidate: Path) -> None:
        if (
            not candidate.exists()
            or not _has_no_reparse_ancestors(candidate)
            or is_forbidden_path(candidate)
            or is_app_protected_path(candidate, protected_roots)
        ):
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

    add_target("User Temp", tmp)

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

    roaming = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    for opera_name in ("Opera Stable", "Opera GX Stable"):
        for base in (lad / "Opera Software" / opera_name, roaming / "Opera Software" / opera_name):
            if not base.exists() or is_reparse_or_symlink(base):
                continue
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
    eligible_files = 0
    eligible_bytes = 0
    protected_recent_files = 0
    protected_recent_bytes = 0
    skipped_reparse = 0
    skipped_inaccessible = 0
    protected_roots = get_protected_app_roots()

    for target in target_list:
        if (
            not target.path.exists()
            or not _has_no_reparse_ancestors(target.path)
            or is_forbidden_path(target.path)
            or is_app_protected_path(target.path, protected_roots)
        ):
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
                            if (
                                is_reparse_or_symlink(entry_path)
                                or is_forbidden_path(entry_path)
                                or is_app_protected_path(entry_path, protected_roots)
                            ):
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
                        ctime_ts = float(st.st_ctime)
                        is_old_24h = ((now - mtime_ts) >= TEMP_MIN_AGE_SECONDS) and (
                            (now - ctime_ts) >= TEMP_MIN_AGE_SECONDS
                        )
                        total_files += 1
                        total_bytes += size_bytes
                        is_temp_recent = bool(target.category == "User Temp" and not is_old_24h)
                        if is_temp_recent:
                            protected_recent_files += 1
                            protected_recent_bytes += size_bytes
                        else:
                            eligible_files += 1
                            eligible_bytes += size_bytes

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
                                "ctime_ts": ctime_ts,
                                "older_than_24h": is_old_24h,
                                "temp_protected_recent": is_temp_recent,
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
        "eligible_total": eligible_files,
        "eligible_bytes": eligible_bytes,
        "protected_recent_total": protected_recent_files,
        "protected_recent_bytes": protected_recent_bytes,
        "category_totals": category_totals,
        "scanned_folders": scanned_folders,
        "skipped_reparse": skipped_reparse,
        "skipped_inaccessible": skipped_inaccessible,
    }


def filter_cleaner_items(
    items: list[dict[str, Any]],
    category: str = "All",
    older_than_24h: bool = False,
) -> list[dict[str, Any]]:
    """Filter scanned items by category and >24h age toggle."""
    filtered = items
    if category and category != "All":
        filtered = [it for it in filtered if it["category"] == category]
    if older_than_24h:
        filtered = [it for it in filtered if it["older_than_24h"]]
    return filtered


def paginate_items(
    items: list[dict[str, Any]],
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    category: str = "All",
    older_than_24h: bool = False,
) -> dict[str, Any]:
    """Filter scanned items by category/age and return a single page for review."""
    filtered = filter_cleaner_items(items, category=category, older_than_24h=older_than_24h)

    total_matching = len(filtered)
    total_matching_bytes = sum(it["size_bytes"] for it in filtered)
    eligible_matching_count = sum(1 for it in filtered if not it.get("temp_protected_recent"))
    eligible_matching_bytes = sum(
        it["size_bytes"] for it in filtered if not it.get("temp_protected_recent")
    )
    protected_matching_count = total_matching - eligible_matching_count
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
        "eligible_matching_count": eligible_matching_count,
        "eligible_matching_bytes": eligible_matching_bytes,
        "protected_matching_count": protected_matching_count,
    }


def _clean_bidi_marks(text: str) -> str:
    return text.replace("\u200e", "").replace("\u200f", "").strip()


def list_recycle_bin() -> dict[str, Any]:
    """Read Recycle Bin items and totals read-only via Windows Shell without modifying anything."""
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


class _COMGUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid_from_str(guid_str: str) -> _COMGUID:
    g = _COMGUID()
    hr = ole32.IIDFromString(guid_str, ctypes.byref(g))
    if hr != 0:
        raise OSError(f"IIDFromString failed for {guid_str}: 0x{hr & 0xFFFFFFFF:08X}")
    return g


_CLSID_FILE_OPERATION = _guid_from_str("{3AD05575-8857-4850-9277-11B85BDB8E09}")
_IID_IFILE_OPERATION = _guid_from_str("{947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8}")
_IID_ISHELL_ITEM = _guid_from_str("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")
_IID_IFILE_OP_PROGRESS_SINK = _guid_from_str("{04B0F1A7-9490-44BC-96E1-429623125292}")
_IID_IUNKNOWN = _guid_from_str("{00000000-0000-0000-C000-000000000046}")

_HRESULT = ctypes.c_long
_VOIDP = ctypes.c_void_p
_CB_QI = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, ctypes.POINTER(_COMGUID), ctypes.POINTER(_VOIDP))
_CB_ADDREF = ctypes.WINFUNCTYPE(wintypes.ULONG, _VOIDP)
_CB_RELEASE = ctypes.WINFUNCTYPE(wintypes.ULONG, _VOIDP)
_CB_VOID = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP)
_CB_HR = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, _HRESULT)
_CB_PRENAME = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, wintypes.LPCWSTR)
_CB_POSTRENAME = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, wintypes.LPCWSTR, _HRESULT, _VOIDP)
_CB_PREMOVE = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, _VOIDP, wintypes.LPCWSTR)
_CB_POSTMOVE = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, _VOIDP, wintypes.LPCWSTR, _HRESULT, _VOIDP)
_CB_PRECOPY = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, _VOIDP, wintypes.LPCWSTR)
_CB_POSTCOPY = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, _VOIDP, wintypes.LPCWSTR, _HRESULT, _VOIDP)
_CB_PREDELETE = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP)
_CB_POSTDELETE = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, _HRESULT, _VOIDP)
_CB_PRENEW = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, wintypes.LPCWSTR)
_CB_POSTNEW = ctypes.WINFUNCTYPE(
    _HRESULT, _VOIDP, wintypes.DWORD, _VOIDP, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, _HRESULT, _VOIDP
)
_CB_PROGRESS = ctypes.WINFUNCTYPE(_HRESULT, _VOIDP, wintypes.UINT, wintypes.UINT)


class _SinkVtbl(ctypes.Structure):
    _fields_ = [
        ("QueryInterface", _CB_QI),
        ("AddRef", _CB_ADDREF),
        ("Release", _CB_RELEASE),
        ("StartOperations", _CB_VOID),
        ("FinishOperations", _CB_HR),
        ("PreRenameItem", _CB_PRENAME),
        ("PostRenameItem", _CB_POSTRENAME),
        ("PreMoveItem", _CB_PREMOVE),
        ("PostMoveItem", _CB_POSTMOVE),
        ("PreCopyItem", _CB_PRECOPY),
        ("PostCopyItem", _CB_POSTCOPY),
        ("PreDeleteItem", _CB_PREDELETE),
        ("PostDeleteItem", _CB_POSTDELETE),
        ("PreNewItem", _CB_PRENEW),
        ("PostNewItem", _CB_POSTNEW),
        ("UpdateProgress", _CB_PROGRESS),
        ("ResetTimer", _CB_VOID),
        ("PauseTimer", _CB_VOID),
        ("ResumeTimer", _CB_VOID),
    ]


class _SinkObj(ctypes.Structure):
    _fields_ = [("lpVtbl", ctypes.POINTER(_SinkVtbl))]


def _vtable_call(ptr: int, slot: int, restype: Any, *argtypes: Any) -> Any:
    vtbl_ptr = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn_addr = vtbl_ptr[slot]
    return ctypes.WINFUNCTYPE(restype, _VOIDP, *argtypes)(fn_addr)


def evaluate_pre_delete_flags(dw_flags: int) -> tuple[int, Optional[str]]:
    """Return S_OK iff TSF_DELETE_RECYCLE_IF_POSSIBLE is set; otherwise E_ABORT."""
    if dw_flags & TSF_DELETE_RECYCLE_IF_POSSIBLE:
        return S_OK, None
    return E_ABORT, f"PreDeleteItem aborted: TSF_DELETE_RECYCLE_IF_POSSIBLE not set (flags=0x{dw_flags:X})"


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


def _resolve_mount_root(path: Path) -> str:
    resolved = os.path.abspath(str(path))
    mount_buf = ctypes.create_unicode_buffer(261)
    if kernel32.GetVolumePathNameW(resolved, mount_buf, len(mount_buf)) and mount_buf.value:
        return mount_buf.value
    drive, _ = os.path.splitdrive(resolved)
    return (drive + "\\") if drive else ""


def query_recycle_bin_drive_info(path: Path) -> dict[str, Any]:
    """Read Recycle Bin enabled status, max capacity, and used bytes for path's drive."""
    try:
        mount_root = _resolve_mount_root(path)
    except OSError as exc:
        return {
            "mount_root": "",
            "enabled": False,
            "max_capacity_bytes": None,
            "used_bytes": 0,
            "free_capacity_bytes": 0,
            "error": f"Cannot resolve drive for {path}: {exc}",
        }

    if not mount_root:
        return {
            "mount_root": "",
            "enabled": False,
            "max_capacity_bytes": None,
            "used_bytes": 0,
            "free_capacity_bytes": 0,
            "error": f"Cannot determine volume mount point for {path}",
        }

    if kernel32.GetDriveTypeW(mount_root) != DRIVE_FIXED:
        return {
            "mount_root": mount_root,
            "enabled": False,
            "max_capacity_bytes": None,
            "used_bytes": 0,
            "free_capacity_bytes": 0,
            "error": f"Recycle Bin unavailable on non-fixed drive ({mount_root})",
        }

    vol_buf = ctypes.create_unicode_buffer(128)
    if not kernel32.GetVolumeNameForVolumeMountPointW(mount_root, vol_buf, len(vol_buf)):
        return {
            "mount_root": mount_root,
            "enabled": False,
            "max_capacity_bytes": None,
            "used_bytes": 0,
            "free_capacity_bytes": 0,
            "error": f"Cannot resolve volume GUID for {mount_root}",
        }

    vol_name = vol_buf.value.strip()
    start = vol_name.find("{")
    end = vol_name.find("}")
    if start < 0 or end <= start:
        return {
            "mount_root": mount_root,
            "enabled": False,
            "max_capacity_bytes": None,
            "used_bytes": 0,
            "free_capacity_bytes": 0,
            "error": f"Invalid volume GUID for {mount_root}",
        }
    guid_key = vol_name[start : end + 1]
    reg_path = rf"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume\{guid_key}"

    max_capacity_bytes: Optional[int] = None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
            nuke, _ = winreg.QueryValueEx(key, "NukeOnDelete")
            if int(nuke) != 0:
                return {
                    "mount_root": mount_root,
                    "enabled": False,
                    "max_capacity_bytes": 0,
                    "used_bytes": 0,
                    "free_capacity_bytes": 0,
                    "error": f"Recycle Bin disabled for drive {mount_root} (NukeOnDelete={nuke})",
                }
            try:
                max_cap_mb, _ = winreg.QueryValueEx(key, "MaxCapacity")
                max_capacity_bytes = max(0, int(max_cap_mb)) * 1024 * 1024
            except OSError:
                max_capacity_bytes = None
    except OSError:
        return {
            "mount_root": mount_root,
            "enabled": False,
            "max_capacity_bytes": None,
            "used_bytes": 0,
            "free_capacity_bytes": 0,
            "error": f"Recycle Bin settings unavailable for drive {mount_root}",
        }

    used_bytes = 0
    try:
        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
        if shell32.SHQueryRecycleBinW(mount_root, ctypes.byref(info)) == 0:
            used_bytes = max(0, int(info.i64Size))
    except Exception:
        used_bytes = 0

    free_capacity_bytes = (
        max(0, max_capacity_bytes - used_bytes) if max_capacity_bytes is not None else None
    )
    return {
        "mount_root": mount_root,
        "enabled": True,
        "max_capacity_bytes": max_capacity_bytes,
        "used_bytes": used_bytes,
        "free_capacity_bytes": free_capacity_bytes,
        "error": None,
    }


def check_recycle_bin_batch_capacity(
    selected_items: list[dict[str, Any]],
    bin_info_fn: Optional[Callable[[Path], dict[str, Any]]] = None,
) -> tuple[bool, Optional[str], dict[str, Any]]:
    """Verify total selected bytes per drive fit inside each drive's Recycle Bin capacity."""
    if not selected_items:
        return True, None, {}
    info_reader = bin_info_fn or query_recycle_bin_drive_info

    per_drive_bytes: dict[str, int] = {}
    sample_by_drive: dict[str, Path] = {}
    for item in selected_items:
        raw_p = str(item.get("path") or "")
        if not raw_p:
            continue
        p = Path(raw_p)
        drive, _ = os.path.splitdrive(os.path.abspath(raw_p))
        key = (drive.upper() + "\\") if drive else "DEFAULT"
        per_drive_bytes[key] = per_drive_bytes.get(key, 0) + max(0, int(item.get("size_bytes", 0)))
        if key not in sample_by_drive:
            sample_by_drive[key] = p

    drive_reports: dict[str, Any] = {}
    for key, needed_bytes in per_drive_bytes.items():
        info = info_reader(sample_by_drive[key])
        drive_reports[key] = {**info, "needed_bytes": needed_bytes}
        if not info.get("enabled"):
            return False, str(info.get("error") or f"Recycle Bin disabled for drive {key}"), drive_reports
        max_cap = info.get("max_capacity_bytes")
        used = int(info.get("used_bytes") or 0)
        if max_cap is not None and (max_cap <= 0 or (used + needed_bytes) > max_cap):
            remaining = max(0, max_cap - used)
            mount = info.get("mount_root") or key
            msg = (
                f"Recycle Bin on {mount} does not have enough capacity: "
                f"selection needs {_format_size_human(needed_bytes)}, "
                f"{_format_size_human(used)} is already in the bin, "
                f"and Recycle Bin capacity is {_format_size_human(max_cap)} "
                f"({_format_size_human(remaining)} free). Empty the Recycle Bin in Windows or select fewer files."
            )
            return False, msg, drive_reports

    return True, None, drive_reports


def check_recycle_bin_enabled_for_path(
    path: Path, size_bytes: int = 0
) -> tuple[bool, Optional[str]]:
    """Verify the target volume is a fixed drive with Recycle Bin enabled and sufficient capacity."""
    info = query_recycle_bin_drive_info(path)
    if not info["enabled"]:
        return False, info["error"]
    max_cap = info.get("max_capacity_bytes")
    if max_cap is not None and max_cap > 0 and size_bytes > max_cap:
        max_cap_mb = int(max_cap // (1024 * 1024))
        return False, f"File exceeds Recycle Bin max size ({max_cap_mb} MB) on {info['mount_root']}"
    return True, None


def move_to_recycle_bin_strict(
    file_path: str,
    size_bytes: int = 0,
    bin_policy_fn: Optional[Callable[[Path, int], tuple[bool, Optional[str]]]] = None,
    force_abort_after_flag_check: bool = False,
) -> dict[str, Any]:
    """Move a file strictly to Recycle Bin via COM IFileOperation + PreDeleteItem sink; never permanent delete."""
    target_path = Path(file_path)
    policy_checker = bin_policy_fn or check_recycle_bin_enabled_for_path
    ok_bin, bin_err = policy_checker(target_path, int(size_bytes))
    if not ok_bin:
        raise PermissionError(bin_err or "Recycle Bin disabled for drive")

    sink_state: dict[str, Any] = {"called": False, "flags": [], "abort_reason": None}

    def on_qi(this: int, riid_ptr: Any, ppv_ptr: Any) -> int:
        riid = bytes(riid_ptr.contents)
        if riid == bytes(_IID_IUNKNOWN) or riid == bytes(_IID_IFILE_OP_PROGRESS_SINK):
            ppv_ptr[0] = this
            return S_OK
        ppv_ptr[0] = 0
        return E_NOINTERFACE

    def on_pre_delete(_this: int, dw_flags: int, _psi_item: int) -> int:
        sink_state["called"] = True
        sink_state["flags"].append(int(dw_flags))
        hr, reason = evaluate_pre_delete_flags(int(dw_flags))
        if hr != S_OK:
            sink_state["abort_reason"] = reason
            return hr
        if force_abort_after_flag_check:
            sink_state["abort_reason"] = "Probe abort after verifying TSF_DELETE_RECYCLE_IF_POSSIBLE"
            return E_ABORT
        return S_OK

    vtbl = _SinkVtbl(
        QueryInterface=_CB_QI(on_qi),
        AddRef=_CB_ADDREF(lambda _this: 1),
        Release=_CB_RELEASE(lambda _this: 1),
        StartOperations=_CB_VOID(lambda _this: S_OK),
        FinishOperations=_CB_HR(lambda _this, _hr: S_OK),
        PreRenameItem=_CB_PRENAME(lambda *_a: S_OK),
        PostRenameItem=_CB_POSTRENAME(lambda *_a: S_OK),
        PreMoveItem=_CB_PREMOVE(lambda *_a: S_OK),
        PostMoveItem=_CB_POSTMOVE(lambda *_a: S_OK),
        PreCopyItem=_CB_PRECOPY(lambda *_a: S_OK),
        PostCopyItem=_CB_POSTCOPY(lambda *_a: S_OK),
        PreDeleteItem=_CB_PREDELETE(on_pre_delete),
        PostDeleteItem=_CB_POSTDELETE(lambda *_a: S_OK),
        PreNewItem=_CB_PRENEW(lambda *_a: S_OK),
        PostNewItem=_CB_POSTNEW(lambda *_a: S_OK),
        UpdateProgress=_CB_PROGRESS(lambda *_a: S_OK),
        ResetTimer=_CB_VOID(lambda _this: S_OK),
        PauseTimer=_CB_VOID(lambda _this: S_OK),
        ResumeTimer=_CB_VOID(lambda _this: S_OK),
    )
    sink_obj = _SinkObj(ctypes.pointer(vtbl))

    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        _VOIDP,
        ctypes.POINTER(_COMGUID),
        ctypes.POINTER(_VOIDP),
    ]
    shell32.SHCreateItemFromParsingName.restype = _HRESULT

    hr_co = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    fileop = ctypes.c_void_p()
    shell_item = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_FILE_OPERATION),
            None,
            CLSCTX_INPROC_SERVER | CLSCTX_LOCAL_SERVER,
            ctypes.byref(_IID_IFILE_OPERATION),
            ctypes.byref(fileop),
        )
        if hr != 0 or not fileop.value:
            raise OSError(f"CoCreateInstance(FileOperation) failed: 0x{hr & 0xFFFFFFFF:08X}")

        op_flags = (
            FOF_NOCONFIRMATION
            | FOF_NOERRORUI
            | FOF_SILENT
            | FOF_ALLOWUNDO
            | FOFX_EARLYFAILURE
            | FOFX_RECYCLEONDELETE
            | FOFX_ADDUNDORECORD
        )
        hr = _vtable_call(fileop.value, 5, _HRESULT, wintypes.DWORD)(fileop.value, op_flags)
        if hr != 0:
            raise OSError(f"IFileOperation.SetOperationFlags failed: 0x{hr & 0xFFFFFFFF:08X}")

        parse_path = os.path.abspath(str(target_path))
        hr = shell32.SHCreateItemFromParsingName(
            parse_path,
            None,
            ctypes.byref(_IID_ISHELL_ITEM),
            ctypes.byref(shell_item),
        )
        if hr != 0 or not shell_item.value:
            raise OSError(f"SHCreateItemFromParsingName failed: 0x{hr & 0xFFFFFFFF:08X}")

        hr = _vtable_call(fileop.value, 18, _HRESULT, _VOIDP, _VOIDP)(
            fileop.value, shell_item.value, ctypes.byref(sink_obj)
        )
        if hr != 0:
            raise OSError(f"IFileOperation.DeleteItem failed: 0x{hr & 0xFFFFFFFF:08X}")

        hr_perf = _vtable_call(fileop.value, 21, _HRESULT)(fileop.value)
        aborted = wintypes.BOOL(0)
        _vtable_call(fileop.value, 22, _HRESULT, ctypes.POINTER(wintypes.BOOL))(
            fileop.value, ctypes.byref(aborted)
        )

        if sink_state["abort_reason"]:
            raise PermissionError(sink_state["abort_reason"])
        if not sink_state["called"]:
            raise PermissionError("IFileOperation aborted: PreDeleteItem sink was not invoked")
        if hr_perf != 0 or aborted.value:
            raise OSError(f"IFileOperation failed/aborted (hr=0x{hr_perf & 0xFFFFFFFF:08X})")

        return sink_state
    finally:
        if shell_item.value:
            _vtable_call(shell_item.value, 2, wintypes.ULONG)(shell_item.value)
        if fileop.value:
            _vtable_call(fileop.value, 2, wintypes.ULONG)(fileop.value)
        if hr_co in (0, 1):
            ole32.CoUninitialize()


def _is_within_approved_roots(
    path: Path, resolved_roots: list[Path]
) -> tuple[bool, Optional[str]]:
    """Verify path and EVERY parent folder up to drive root have no junctions/reparse points."""
    if ".." in path.parts:
        return False, "Path traversal ('..') blocked"
    if is_app_protected_path(path):
        return False, "Protected app path"
    if not resolved_roots:
        return False, "No approved folders provided"

    try:
        resolved_file = path.resolve(strict=True)
    except OSError:
        return False, "Missing or inaccessible path"

    matching_root: Optional[Path] = None
    for root in resolved_roots:
        if resolved_file.is_relative_to(root):
            matching_root = root
            break
    if matching_root is None:
        return False, "Outside approved folders"

    # Walk ALL parent folders from file's parent up to drive root so no ancestor junction is missed
    cur = path.parent
    reached_root = False
    while True:
        if is_reparse_or_symlink(cur):
            return False, "Parent link or junction detected"
        try:
            if cur.resolve(strict=True) == matching_root:
                reached_root = True
        except OSError:
            return False, "Unresolvable parent folder"
        if cur.parent == cur:
            break
        cur = cur.parent

    if not reached_root:
        return False, "Outside approved folders"

    return True, None


def _is_systemic_bin_error(exc: Exception) -> bool:
    """Return True if failure indicates a fatal Recycle Bin / drive-wide safeguard condition."""
    msg = str(exc).lower()
    markers = (
        "recycle bin disabled",
        "nukeondelete",
        "tsf_delete_recycle_if_possible",
        "predeleteitem aborted",
        "does not have enough capacity",
        "recycle bin max size",
        "cannot resolve drive",
        "cannot determine volume",
        "non-fixed drive",
        "access is denied",
        "winerror 5",
        "0x80070005",
    )
    return any(m in msg for m in markers)


def _process_single_cleaner_item(
    item_id: str,
    by_id: dict[str, dict[str, Any]],
    *,
    resolved_roots: list[Path],
    user_temp_resolved_dir: Optional[Path],
    now: float,
    trash_fn: Optional[Callable[[str], Any]],
    bin_policy_fn: Optional[Callable[[Path, int], tuple[bool, Optional[str]]]],
    log_path: Optional[Path],
) -> tuple[str, str, int, Optional[str], bool]:
    """Recheck all safety rules and move one file strictly to Recycle Bin.

    Returns (outcome, reason, size_bytes, skipped_subkind, is_systemic_error).
    """
    item = by_id.get(item_id)
    if item is None:
        append_cleaner_log("FAILED_UNKNOWN_ID", f"{item_id} (Item not in latest scan)", log_path=log_path)
        return "failed", "Item not in latest scan", 0, None, False

    raw_path = str(item.get("path") or "")
    path = Path(raw_path)
    size_bytes = int(item.get("size_bytes", 0))
    expected_mtime = item.get("mtime_ts")
    expected_ctime = item.get("ctime_ts")

    if ".." in path.parts:
        append_cleaner_log("FAILED_PATH_TRAVERSAL", f"{raw_path} (Path traversal ('..') blocked)", log_path=log_path)
        return "failed", "Path traversal ('..') blocked", size_bytes, None, False
    if is_shortcut_file(path):
        append_cleaner_log("SKIPPED_SHORTCUT", f"{raw_path} (Shortcut file (.lnk/.url))", log_path=log_path)
        return "skipped", "Shortcut file (.lnk/.url)", size_bytes, "other", False
    if is_forbidden_path(path):
        append_cleaner_log("FAILED_FORBIDDEN_PATH", f"{raw_path} (Protected path blocked)", log_path=log_path)
        return "failed", "Protected path blocked", size_bytes, None, False

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        append_cleaner_log("SKIPPED_MISSING", f"{raw_path} (Missing (removed after scan))", log_path=log_path)
        return "skipped", "Missing (removed after scan)", size_bytes, "other", False
    except OSError:
        append_cleaner_log("FAILED_INACCESSIBLE", f"{raw_path} (Inaccessible path)", log_path=log_path)
        return "failed", "Inaccessible path", size_bytes, None, True

    if stat.S_ISLNK(st.st_mode) or ((getattr(st, "st_file_attributes", 0) or 0) & FILE_ATTRIBUTE_REPARSE_POINT):
        append_cleaner_log("SKIPPED_REPARSE", f"{raw_path} (Link or junction)", log_path=log_path)
        return "skipped", "Link or junction", size_bytes, "other", False
    if stat.S_ISDIR(st.st_mode):
        append_cleaner_log("SKIPPED_DIRECTORY", f"{raw_path} (Replaced by directory)", log_path=log_path)
        return "skipped", "Replaced by directory", size_bytes, "other", False

    within_ok, within_err = _is_within_approved_roots(path, resolved_roots)
    if not within_ok:
        msg = within_err or "Outside approved folders"
        append_cleaner_log("FAILED_OUTSIDE_ROOTS", f"{raw_path} ({msg})", log_path=log_path)
        return "failed", msg, size_bytes, None, False

    is_temp_item = str(item.get("category") or "") == "User Temp"
    if not is_temp_item and user_temp_resolved_dir is not None and "test_sandbox" not in [p.lower() for p in path.parts]:
        try:
            if path.resolve(strict=True).is_relative_to(user_temp_resolved_dir):
                is_temp_item = True
        except OSError:
            pass
    if is_temp_item:
        age_m = now - float(st.st_mtime)
        age_c = now - float(st.st_ctime)
        if age_m < TEMP_MIN_AGE_SECONDS or age_c < TEMP_MIN_AGE_SECONDS:
            reason = "Temp file newer than 24h (created or modified)"
            append_cleaner_log("SKIPPED_TOO_RECENT", f"{raw_path} ({reason})", log_path=log_path)
            return "skipped", reason, size_bytes, "too_recent", False

    if (
        int(st.st_size) != size_bytes
        or (expected_mtime is not None and abs(float(st.st_mtime) - float(expected_mtime)) > 1e-3)
        or (expected_ctime is not None and abs(float(st.st_ctime) - float(expected_ctime)) > 1e-3)
    ):
        reason = "Changed or replaced after scan"
        append_cleaner_log("SKIPPED_CHANGED_AFTER_SCAN", f"{raw_path} ({reason})", log_path=log_path)
        return "skipped", reason, size_bytes, "changed", False

    in_use_blocked, in_use_err = _probe_file_in_use(path)
    if in_use_blocked:
        if in_use_err == ERROR_SHARING_VIOLATION:
            append_cleaner_log("SKIPPED_IN_USE", f"{raw_path} (File in use)", log_path=log_path)
            return "skipped", "File in use", size_bytes, "in_use", False
        reason = f"In-use check indeterminate (err={in_use_err})"
        append_cleaner_log("SKIPPED_IN_USE_UNKNOWN", f"{raw_path} ({reason})", log_path=log_path)
        return "skipped", reason, size_bytes, "in_use", False

    try:
        if trash_fn is not None:
            if bin_policy_fn is not None:
                ok_bin, bin_err = bin_policy_fn(path, size_bytes)
                if not ok_bin:
                    raise PermissionError(bin_err or "Recycle Bin disabled for drive")
            trash_fn(str(path))
        else:
            move_to_recycle_bin_strict(
                str(path),
                size_bytes=size_bytes,
                bin_policy_fn=bin_policy_fn,
            )
        append_cleaner_log("MOVED_TO_BIN", f"{path} ({size_bytes} bytes)", log_path=log_path)
        return "moved", "Moved to Recycle Bin", size_bytes, None, False
    except Exception as exc:
        # Never fall back to permanent deletion on move failure
        reason = f"Move failed: {exc}"
        append_cleaner_log("FAILED_MOVE", f"{raw_path} ({reason})", log_path=log_path)
        return "failed", reason, size_bytes, None, _is_systemic_bin_error(exc)


def delete_cleaner_items_batched(
    item_ids: list[str],
    scanned_items: list[dict[str, Any]],
    batch_size: int = CLEANER_BATCH_SIZE,
    trash_fn: Optional[Callable[[str], Any]] = None,
    log_path: Optional[Path] = None,
    allowed_roots: Optional[Iterable[Path]] = None,
    bin_policy_fn: Optional[Callable[[Path, int], tuple[bool, Optional[str]]]] = None,
    bin_info_fn: Optional[Callable[[Path], dict[str, Any]]] = None,
    cancel_event: Optional[Any] = None,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    now_ts: Optional[float] = None,
    check_capacity: bool = True,
) -> dict[str, Any]:
    """Move selected files in batches of 250 with pre-flight bin capacity check, logging, and cancellation."""
    ordered_ids = list(dict.fromkeys(item_ids or []))
    total_selected = len(ordered_ids)
    if total_selected == 0:
        return {
            "ok": False,
            "moved_count": 0,
            "moved_bytes": 0,
            "deleted_count": 0,
            "deleted_bytes": 0,
            "deleted_ids": [],
            "skipped_count": 0,
            "skipped_in_use": 0,
            "skipped_reasons": {},
            "failed_count": 0,
            "errors": 0,
            "failed_reasons": {},
            "cancelled": False,
            "cancelled_remaining": 0,
            "systemic_stopped": False,
            "systemic_error": None,
            "blocked_by_capacity": False,
            "batches_completed": 0,
            "total_batches": 0,
            "selected_total": 0,
            "details": [],
            "note": "No files were selected.",
            "log_path": str(get_cleaner_log_path(log_path)),
        }

    now = time.time() if now_ts is None else now_ts
    by_id = {item["id"]: item for item in scanned_items}

    # Pre-flight per-drive Recycle Bin capacity check before moving any file
    if check_capacity or bin_info_fn is not None:
        selected_objs = [by_id[iid] for iid in ordered_ids if iid in by_id]
        cap_ok, cap_err, _cap_details = check_recycle_bin_batch_capacity(
            selected_objs, bin_info_fn=bin_info_fn
        )
        if not cap_ok:
            append_cleaner_log("CAPACITY_CHECK_REFUSED", str(cap_err), log_path=log_path)
            return {
                "ok": False,
                "blocked_by_capacity": True,
                "error": cap_err,
                "moved_count": 0,
                "moved_bytes": 0,
                "deleted_count": 0,
                "deleted_bytes": 0,
                "deleted_ids": [],
                "skipped_count": 0,
                "skipped_in_use": 0,
                "skipped_reasons": {},
                "failed_count": 0,
                "errors": 0,
                "failed_reasons": {},
                "cancelled": False,
                "cancelled_remaining": total_selected,
                "systemic_stopped": True,
                "systemic_error": cap_err,
                "batches_completed": 0,
                "total_batches": math.ceil(total_selected / max(1, int(batch_size))),
                "selected_total": total_selected,
                "details": [],
                "log_path": str(get_cleaner_log_path(log_path)),
            }

    raw_roots = list(allowed_roots) if allowed_roots is not None else [
        t.path for t in build_default_scan_targets()
    ]
    resolved_roots: list[Path] = []
    for root in raw_roots:
        try:
            if _has_no_reparse_ancestors(root):
                resolved_roots.append(root.resolve(strict=True))
        except OSError:
            continue

    user_temp_resolved = (
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Temp"
    )
    try:
        user_temp_resolved_dir: Optional[Path] = user_temp_resolved.resolve()
    except OSError:
        user_temp_resolved_dir = None

    safe_batch = max(1, int(batch_size))
    total_batches = math.ceil(total_selected / safe_batch)

    deleted_ids: list[str] = []
    moved_bytes = 0
    skipped_count = 0
    skipped_in_use = 0
    failed_count = 0
    skipped_reasons: dict[str, int] = {}
    failed_reasons: dict[str, int] = {}
    details: list[dict[str, str]] = []
    cancelled = False
    systemic_stopped = False
    systemic_error: Optional[str] = None
    processed = 0
    batches_completed = 0

    for b_idx in range(total_batches):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break

        start_i = b_idx * safe_batch
        chunk = ordered_ids[start_i : start_i + safe_batch]
        b_moved = 0
        b_skipped = 0
        b_failed = 0
        b_systemic_msgs: list[str] = []

        for idx_in_batch, iid in enumerate(chunk):
            if idx_in_batch > 0 and idx_in_batch % 25 == 0 and cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break

            outcome, reason, sz, skip_kind, is_sys = _process_single_cleaner_item(
                iid,
                by_id,
                resolved_roots=resolved_roots,
                user_temp_resolved_dir=user_temp_resolved_dir,
                now=now,
                trash_fn=trash_fn,
                bin_policy_fn=bin_policy_fn,
                log_path=log_path,
            )
            processed += 1
            raw_p = str((by_id.get(iid) or {}).get("path") or iid)
            if len(details) < 500:
                details.append({"path": raw_p, "status": outcome, "reason": reason})

            if outcome == "moved":
                deleted_ids.append(iid)
                moved_bytes += sz
                b_moved += 1
            elif outcome == "skipped":
                skipped_count += 1
                b_skipped += 1
                if skip_kind == "in_use":
                    skipped_in_use += 1
                skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            else:
                failed_count += 1
                b_failed += 1
                failed_reasons[reason] = failed_reasons.get(reason, 0) + 1
                if is_sys:
                    b_systemic_msgs.append(reason)
                    # Immediate stop on fatal Recycle Bin policy / flag / capacity errors
                    if any(
                        tok in reason.lower()
                        for tok in (
                            "nukeondelete",
                            "tsf_delete_recycle_if_possible",
                            "predeleteitem",
                            "recycle bin disabled",
                            "recycle bin max size",
                            "does not have enough capacity",
                        )
                    ):
                        systemic_stopped = True
                        systemic_error = reason
                        break

            if progress_cb is not None and (processed % 25 == 0 or processed == total_selected):
                progress_cb(
                    {
                        "processed": processed,
                        "total": total_selected,
                        "pct": round((processed / total_selected) * 100.0, 1),
                        "current_batch": b_idx + 1,
                        "total_batches": total_batches,
                        "moved_count": len(deleted_ids),
                        "moved_bytes": moved_bytes,
                        "skipped_count": skipped_count,
                        "failed_count": failed_count,
                    }
                )

        if (
            not systemic_stopped
            and b_moved == 0
            and b_skipped == 0
            and b_failed >= min(len(chunk), 5)
            and b_failed > 0
            and len(b_systemic_msgs) == b_failed
        ):
            systemic_stopped = True
            systemic_error = b_systemic_msgs[0]

        batches_completed += 1
        append_cleaner_log(
            "BATCH_MOVE_TO_BIN",
            (
                f"batch={b_idx + 1}/{total_batches}, processed={b_moved + b_skipped + b_failed}, "
                f"moved={b_moved}, skipped={b_skipped}, failed={b_failed}, "
                f"cancelled={cancelled}, systemic_stopped={systemic_stopped}"
            ),
            log_path=log_path,
        )
        if systemic_stopped:
            append_cleaner_log("BATCH_STOPPED_SYSTEMIC", str(systemic_error), log_path=log_path)
            break
        if cancelled:
            break

    cancelled_remaining = max(0, total_selected - processed)
    append_cleaner_log(
        "SUMMARY_MOVE_TO_BIN",
        (
            f"moved={len(deleted_ids)}, bytes={moved_bytes}, "
            f"skipped={skipped_count}, failed={failed_count}, "
            f"cancelled_remaining={cancelled_remaining}"
        ),
        log_path=log_path,
    )

    return {
        "ok": True,
        "blocked_by_capacity": False,
        "moved_count": len(deleted_ids),
        "moved_bytes": moved_bytes,
        "deleted_count": len(deleted_ids),
        "deleted_bytes": moved_bytes,
        "deleted_ids": deleted_ids,
        "skipped_count": skipped_count,
        "skipped_in_use": skipped_in_use,
        "skipped_reasons": skipped_reasons,
        "failed_count": failed_count,
        "errors": failed_count,
        "failed_reasons": failed_reasons,
        "cancelled": cancelled,
        "cancelled_remaining": cancelled_remaining,
        "systemic_stopped": systemic_stopped,
        "systemic_error": systemic_error,
        "batches_completed": batches_completed,
        "total_batches": total_batches,
        "selected_total": total_selected,
        "details": details,
        "log_path": str(get_cleaner_log_path(log_path)),
    }


def delete_cleaner_items(
    item_ids: list[str],
    scanned_items: list[dict[str, Any]],
    trash_fn: Optional[Callable[[str], Any]] = None,
    log_path: Optional[Path] = None,
    allowed_roots: Optional[Iterable[Path]] = None,
    bin_policy_fn: Optional[Callable[[Path, int], tuple[bool, Optional[str]]]] = None,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Recheck every path right before moving ticked files strictly to Recycle Bin (never permanent)."""
    return delete_cleaner_items_batched(
        item_ids=item_ids,
        scanned_items=scanned_items,
        batch_size=max(1, len(item_ids or [])),
        trash_fn=trash_fn,
        log_path=log_path,
        allowed_roots=allowed_roots,
        bin_policy_fn=bin_policy_fn,
        now_ts=now_ts,
        check_capacity=False,
    )


def scan_cleaner(targets: Optional[list[ScanTarget]] = None) -> dict[str, Any]:
    """Perform a read-only scan across %LOCALAPPDATA%\\Temp and Browser Caches."""
    resolved_targets = build_default_scan_targets() if targets is None else targets
    file_scan = scan_targets(resolved_targets)
    running_browsers = detect_running_browsers()
    running_installers = detect_running_installers()

    return {
        "mode": "Safe Cleaner Ready",
        "deletion_enabled": True,
        "scanned": True,
        "running_browsers": running_browsers,
        "running_installers": running_installers,
        **file_scan,
    }


def _set_file_created_and_modified(path: Path, ts: float) -> None:
    """Set both Windows NTFS creation time and last-write time on sandbox dummy files."""
    os.utime(path, (ts, ts))
    if os.name != "nt":
        return
    win_ticks = int((ts + 11644473600.0) * 10_000_000)
    ft = wintypes.FILETIME(win_ticks & 0xFFFFFFFF, (win_ticks >> 32) & 0xFFFFFFFF)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    h = kernel32.CreateFileW(
        _to_win32_long_path(path),
        GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if h != INVALID_HANDLE_VALUE:
        try:
            kernel32.SetFileTime(h, ctypes.byref(ft), ctypes.byref(ft), ctypes.byref(ft))
        finally:
            kernel32.CloseHandle(h)


class SandboxCleanerBackend:
    """Isolated dummy folder & mocked Recycle Bin backend for safe Stage 5 interactive testing."""

    def __init__(self, sandbox_root: Path) -> None:
        self.root = sandbox_root
        self.temp_dir = self.root / "Temp"
        self.cache_dir = self.root / "ChromeCache" / "Default" / "Cache" / "Cache_Data"
        self.mock_bin_dir = self.root / "MockRecycleBin"
        self.log_path = self.root / "cleaner_sandbox.log"
        self._meta_path = self.mock_bin_dir / "_manifest.json"
        self._seed_if_empty()

    def _seed_if_empty(self) -> None:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.mock_bin_dir.mkdir(parents=True, exist_ok=True)

        existing_files = list(self.temp_dir.glob("*")) + list(self.cache_dir.glob("*"))
        if not existing_files:
            old_f = self.temp_dir / "dummy_shader_cache.tmp"
            old_f.write_bytes(b"S" * 24_576)
            old_ts = time.time() - 95_000
            _set_file_created_and_modified(old_f, old_ts)

            new_f = self.temp_dir / "dummy_recent_build.tmp"
            new_f.write_bytes(b"B" * 8_192)

            c1 = self.cache_dir / "f_dummy_001"
            c1.write_bytes(b"C" * 65_536)
            _set_file_created_and_modified(c1, old_ts)

            c2 = self.cache_dir / "f_dummy_002"
            c2.write_bytes(b"D" * 16_384)

    def _load_manifest(self) -> list[dict[str, Any]]:
        if not self._meta_path.exists():
            return []
        try:
            data = json.loads(self._meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _save_manifest(self, rows: list[dict[str, Any]]) -> None:
        self._meta_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")

    def scan(self) -> dict[str, Any]:
        targets = [
            ScanTarget("User Temp", self.temp_dir),
            ScanTarget("Chrome Cache", self.cache_dir),
        ]
        file_scan = scan_targets(targets)
        return {
            "mode": "Sandbox Test Mode (Dummy folders & mocked bin only)",
            "deletion_enabled": True,
            "sandbox_mode": True,
            "scanned": True,
            "running_browsers": [],
            "running_installers": [],
            **file_scan,
        }

    def move_to_mock_bin(self, file_path: str) -> None:
        src = Path(file_path)
        resolved_src = src.resolve(strict=True)
        resolved_root = self.root.resolve(strict=True)
        if not resolved_src.is_relative_to(resolved_root):
            raise PermissionError(f"Sandbox guard blocked path outside sandbox: {file_path}")
        dest_name = f"{int(time.time() * 1000)}_{src.name}"
        dest = self.mock_bin_dir / dest_name
        size_bytes = src.stat().st_size
        shutil.move(str(src), str(dest))
        rows = self._load_manifest()
        rows.append(
            {
                "stored_name": dest_name,
                "name": src.name,
                "original_path": str(src),
                "size_bytes": int(size_bytes),
                "deleted_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
        )
        self._save_manifest(rows)

    def list_bin(self) -> dict[str, Any]:
        rows = self._load_manifest()
        total_bytes = sum(int(r.get("size_bytes", 0)) for r in rows)
        return {
            "recycle_bin_count": len(rows),
            "recycle_bin_size_bytes": total_bytes,
            "recycle_bin_size_mb": round(total_bytes / (1024 * 1024), 1),
            "recycle_bin_items": [
                {
                    "name": r["name"],
                    "original_path": r["original_path"],
                    "size_bytes": r["size_bytes"],
                    "deleted_at": r["deleted_at"],
                }
                for r in rows
            ],
        }
