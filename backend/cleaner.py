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

import psutil
from send2trash import send2trash

from backend.config import get_data_dir, get_resource_dir

kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
FILE_ATTRIBUTE_NORMAL = 0x00000080
GENERIC_READ = 0x80000000
OPEN_EXISTING = 3
ERROR_SHARING_VIOLATION = 32
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
CREATE_NO_WINDOW = 0x08000000
DEFAULT_PAGE_SIZE = 100

SHERB_NOCONFIRMATION = 0x00000001
SHERB_NOPROGRESSUI = 0x00000002
SHERB_NOSOUND = 0x00000004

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
        if "appdata" not in parts_lower and "test_sandbox" not in parts_lower:
            return True
    return False


def is_file_in_use(path: Path) -> bool:
    """Return True if another process holds an open handle on the file (share=0 probe)."""
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        str(path),
        GENERIC_READ,
        0,  # exclusive check: fails with ERROR_SHARING_VIOLATION if open anywhere
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        err = kernel32.GetLastError()
        return err == ERROR_SHARING_VIOLATION
    kernel32.CloseHandle(handle)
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
    protected_roots = get_protected_app_roots()

    def add_target(category: str, candidate: Path) -> None:
        if (
            not candidate.exists()
            or is_reparse_or_symlink(candidate)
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
    add_target("User Temp", lad / "Temp")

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
            or is_reparse_or_symlink(target.path)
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


def _default_empty_recycle_bin() -> None:
    rc = shell32.SHEmptyRecycleBinW(
        None,
        None,
        SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND,
    )
    if rc != 0:
        raise OSError(f"SHEmptyRecycleBinW returned 0x{rc & 0xFFFFFFFF:08X}")


def _is_within_approved_roots(
    path: Path, resolved_roots: list[Path]
) -> tuple[bool, Optional[str]]:
    """Verify path and every parent up to an approved root are real paths without reparse points."""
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

    # Walk parents from file's parent up to matching_root to ensure no intermediate junction/symlink
    cur = path.parent
    while True:
        if is_reparse_or_symlink(cur):
            return False, "Parent link or junction detected"
        try:
            if cur.resolve(strict=True) == matching_root:
                break
        except OSError:
            return False, "Unresolvable parent folder"
        if cur.parent == cur:
            return False, "Outside approved folders"
        cur = cur.parent

    return True, None


def delete_cleaner_items(
    item_ids: list[str],
    scanned_items: list[dict[str, Any]],
    trash_fn: Optional[Callable[[str], None]] = None,
    log_path: Optional[Path] = None,
    allowed_roots: Optional[Iterable[Path]] = None,
) -> dict[str, Any]:
    """Recheck every path right before moving ticked files to Recycle Bin; never falls back to permanent delete."""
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

    mover = trash_fn or send2trash
    by_id = {item["id"]: item for item in scanned_items}

    raw_roots = list(allowed_roots) if allowed_roots is not None else [
        t.path for t in build_default_scan_targets()
    ]
    resolved_roots: list[Path] = []
    for root in raw_roots:
        try:
            if not is_reparse_or_symlink(root):
                resolved_roots.append(root.resolve(strict=True))
        except OSError:
            continue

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

        if int(st.st_size) != size_bytes or (
            expected_mtime is not None and abs(float(st.st_mtime) - float(expected_mtime)) > 1e-3
        ):
            record_skip("Changed or replaced after scan", raw_path, "SKIPPED_CHANGED_AFTER_SCAN")
            continue

        if is_file_in_use(path):
            skipped_in_use += 1
            record_skip("File in use", raw_path, "SKIPPED_IN_USE")
            continue

        try:
            mover(str(path))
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


def empty_recycle_bin(
    empty_fn: Optional[Callable[[], None]] = None,
    bin_reader: Optional[Callable[[], dict[str, Any]]] = None,
    log_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Permanently empty the Recycle Bin after explicit user confirmation and log the action."""
    reader = bin_reader or list_recycle_bin
    before = reader()
    count = int(before.get("recycle_bin_count", 0))
    total_bytes = int(before.get("recycle_bin_size_bytes", 0))

    if count == 0 and not before.get("recycle_bin_items"):
        append_cleaner_log("EMPTY_BIN_SKIPPED", "Recycle Bin already empty", log_path=log_path)
        return {
            "ok": True,
            "emptied_count": 0,
            "emptied_bytes": 0,
            "note": "Recycle Bin is already empty.",
            **before,
        }

    runner = empty_fn or _default_empty_recycle_bin
    try:
        runner()
    except OSError as exc:
        append_cleaner_log("EMPTY_BIN_ERROR", str(exc), log_path=log_path)
        return {
            "ok": False,
            "emptied_count": 0,
            "emptied_bytes": 0,
            "error": str(exc),
            **before,
        }

    append_cleaner_log(
        "EMPTY_BIN_PERMANENT",
        f"emptied={count} items, bytes={total_bytes}",
        log_path=log_path,
    )
    after = reader()
    return {
        "ok": True,
        "emptied_count": count,
        "emptied_bytes": total_bytes,
        "log_path": str(get_cleaner_log_path(log_path)),
        **after,
    }


def scan_cleaner(targets: Optional[list[ScanTarget]] = None) -> dict[str, Any]:
    """Perform a read-only scan across User Temp, Browser Caches, and Recycle Bin."""
    resolved_targets = build_default_scan_targets() if targets is None else targets
    file_scan = scan_targets(resolved_targets)
    bin_info = list_recycle_bin()
    running_browsers = detect_running_browsers()

    return {
        "mode": "Safe Cleaner Ready",
        "deletion_enabled": True,
        "scanned": True,
        "running_browsers": running_browsers,
        **file_scan,
        **bin_info,
    }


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
            os.utime(old_f, (old_ts, old_ts))

            new_f = self.temp_dir / "dummy_recent_build.tmp"
            new_f.write_bytes(b"B" * 8_192)

            c1 = self.cache_dir / "f_dummy_001"
            c1.write_bytes(b"C" * 65_536)
            os.utime(c1, (old_ts, old_ts))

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
        bin_info = self.list_bin()
        return {
            "mode": "Sandbox Test Mode (Dummy folders & mocked bin only)",
            "deletion_enabled": True,
            "sandbox_mode": True,
            "scanned": True,
            "running_browsers": [],
            **file_scan,
            **bin_info,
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

    def empty_mock_bin(self) -> None:
        for child in self.mock_bin_dir.iterdir():
            if child.is_file():
                child.unlink()
        self._save_manifest([])
