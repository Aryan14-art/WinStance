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
    attrs = getattr(st, "st_file_attributes", 0)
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
                                "temp_protected_recent": bool(
                                    target.category == "User Temp" and not is_old_24h
                                ),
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


def check_recycle_bin_enabled_for_path(
    path: Path, size_bytes: int = 0
) -> tuple[bool, Optional[str]]:
    """Verify the target volume is a fixed drive with Recycle Bin enabled and sufficient capacity."""
    try:
        resolved = os.path.abspath(str(path))
    except OSError as exc:
        return False, f"Cannot resolve drive for {path}: {exc}"

    mount_buf = ctypes.create_unicode_buffer(261)
    if not kernel32.GetVolumePathNameW(resolved, mount_buf, len(mount_buf)):
        drive, _ = os.path.splitdrive(resolved)
        mount_root = (drive + "\\") if drive else ""
    else:
        mount_root = mount_buf.value

    if not mount_root:
        return False, f"Cannot determine volume mount point for {path}"

    if kernel32.GetDriveTypeW(mount_root) != DRIVE_FIXED:
        return False, f"Recycle Bin unavailable on non-fixed drive ({mount_root})"

    vol_buf = ctypes.create_unicode_buffer(128)
    if not kernel32.GetVolumeNameForVolumeMountPointW(mount_root, vol_buf, len(vol_buf)):
        return False, f"Cannot resolve volume GUID for {mount_root}"

    vol_name = vol_buf.value.strip()
    start = vol_name.find("{")
    end = vol_name.find("}")
    if start < 0 or end <= start:
        return False, f"Invalid volume GUID for {mount_root}"
    guid_key = vol_name[start : end + 1]

    reg_path = rf"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume\{guid_key}"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
            nuke, _ = winreg.QueryValueEx(key, "NukeOnDelete")
            if int(nuke) != 0:
                return False, f"Recycle Bin disabled for drive {mount_root} (NukeOnDelete={nuke})"
            try:
                max_cap_mb, _ = winreg.QueryValueEx(key, "MaxCapacity")
                if int(max_cap_mb) > 0 and size_bytes > int(max_cap_mb) * 1024 * 1024:
                    return False, f"File exceeds Recycle Bin max size ({max_cap_mb} MB) on {mount_root}"
            except OSError:
                pass
    except OSError:
        return False, f"Recycle Bin settings unavailable for drive {mount_root}"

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
    id_set = set(item_ids or [])
    if not id_set:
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
            "details": [],
            "note": "No files were selected.",
        }

    now = time.time() if now_ts is None else now_ts
    by_id = {item["id"]: item for item in scanned_items}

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
        user_temp_key = os.path.normcase(str(user_temp_resolved.resolve()))
    except OSError:
        user_temp_key = os.path.normcase(str(user_temp_resolved))

    deleted_ids: list[str] = []
    moved_bytes = 0
    skipped_count = 0
    skipped_in_use = 0
    failed_count = 0
    skipped_reasons: dict[str, int] = {}
    failed_reasons: dict[str, int] = {}
    details: list[dict[str, str]] = []

    def record_skip(reason: str, path_str: str, tag: str) -> None:
        nonlocal skipped_count
        skipped_count += 1
        skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
        details.append({"path": path_str, "status": "skipped", "reason": reason})
        append_cleaner_log(tag, f"{path_str} ({reason})", log_path=log_path)

    def record_fail(reason: str, path_str: str, tag: str) -> None:
        nonlocal failed_count
        failed_count += 1
        failed_reasons[reason] = failed_reasons.get(reason, 0) + 1
        details.append({"path": path_str, "status": "failed", "reason": reason})
        append_cleaner_log(tag, f"{path_str} ({reason})", log_path=log_path)

    for item_id in item_ids:
        item = by_id.get(item_id)
        if item is None:
            record_fail("Item not in latest scan", item_id, "FAILED_UNKNOWN_ID")
            continue

        raw_path = str(item.get("path") or "")
        path = Path(raw_path)
        size_bytes = int(item.get("size_bytes", 0))
        expected_mtime = item.get("mtime_ts")
        expected_ctime = item.get("ctime_ts")

        if ".." in path.parts:
            record_fail("Path traversal ('..') blocked", raw_path, "FAILED_PATH_TRAVERSAL")
            continue
        if is_shortcut_file(path):
            record_skip("Shortcut file (.lnk/.url)", raw_path, "SKIPPED_SHORTCUT")
            continue
        if is_forbidden_path(path):
            record_fail("Protected path blocked", raw_path, "FAILED_FORBIDDEN_PATH")
            continue

        try:
            st = os.lstat(path)
        except FileNotFoundError:
            record_skip("Missing (removed after scan)", raw_path, "SKIPPED_MISSING")
            continue
        except OSError:
            record_fail("Inaccessible path", raw_path, "FAILED_INACCESSIBLE")
            continue

        if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT):
            record_skip("Link or junction", raw_path, "SKIPPED_REPARSE")
            continue
        if stat.S_ISDIR(st.st_mode):
            record_skip("Replaced by directory", raw_path, "SKIPPED_DIRECTORY")
            continue

        within_ok, within_err = _is_within_approved_roots(path, resolved_roots)
        if not within_ok:
            record_fail(within_err or "Outside approved folders", raw_path, "FAILED_OUTSIDE_ROOTS")
            continue

        is_temp_item = str(item.get("category") or "") == "User Temp"
        if not is_temp_item and "test_sandbox" not in [p.lower() for p in path.parts]:
            try:
                if path.resolve(strict=True).is_relative_to(user_temp_resolved.resolve()):
                    is_temp_item = True
            except OSError:
                pass
        if is_temp_item:
            age_m = now - float(st.st_mtime)
            age_c = now - float(st.st_ctime)
            if age_m < TEMP_MIN_AGE_SECONDS or age_c < TEMP_MIN_AGE_SECONDS:
                record_skip(
                    "Temp file newer than 24h (created or modified)",
                    raw_path,
                    "SKIPPED_TOO_RECENT",
                )
                continue

        if (
            int(st.st_size) != size_bytes
            or (expected_mtime is not None and abs(float(st.st_mtime) - float(expected_mtime)) > 1e-3)
            or (expected_ctime is not None and abs(float(st.st_ctime) - float(expected_ctime)) > 1e-3)
        ):
            record_skip("Changed or replaced after scan", raw_path, "SKIPPED_CHANGED_AFTER_SCAN")
            continue

        in_use_blocked, in_use_err = _probe_file_in_use(path)
        if in_use_blocked:
            if in_use_err == ERROR_SHARING_VIOLATION:
                skipped_in_use += 1
                record_skip("File in use", raw_path, "SKIPPED_IN_USE")
            else:
                record_skip(
                    f"In-use check indeterminate (err={in_use_err})",
                    raw_path,
                    "SKIPPED_IN_USE_UNKNOWN",
                )
            continue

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
            deleted_ids.append(item_id)
            moved_bytes += size_bytes
            details.append({"path": raw_path, "status": "moved", "reason": "Moved to Recycle Bin"})
            append_cleaner_log("MOVED_TO_BIN", f"{path} ({size_bytes} bytes)", log_path=log_path)
        except Exception as exc:
            # Never fall back to permanent deletion on move failure
            record_fail(f"Move failed: {exc}", raw_path, "FAILED_MOVE")

    append_cleaner_log(
        "SUMMARY_MOVE_TO_BIN",
        (
            f"moved={len(deleted_ids)}, bytes={moved_bytes}, "
            f"skipped={skipped_count}, failed={failed_count}"
        ),
        log_path=log_path,
    )

    return {
        "ok": True,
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
        "details": details,
        "log_path": str(get_cleaner_log_path(log_path)),
    }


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
