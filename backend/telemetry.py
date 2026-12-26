"""Live Windows 11 hardware telemetry for Stage 2 (strictly driverless and unprivileged)."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time
from typing import Any, Optional
import winreg

import psutil

try:
    import pynvml
except ImportError:  # pragma: no cover
    pynvml = None  # type: ignore[assignment]

kernel32 = ctypes.windll.kernel32
ntdll = ctypes.windll.ntdll
pdh = ctypes.windll.pdh
setupapi = ctypes.windll.setupapi

SystemProcessInformation = 5
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004

setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
kernel32.CreateFileW.restype = wintypes.HANDLE

PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2
PDH_CSTATUS_VALID_DATA = 0x00000000
PDH_CSTATUS_NEW_DATA = 0x00000001
DXGI_ADAPTER_FLAG_SOFTWARE = 2
NVIDIA_VENDOR_ID = 0x10DE
CREATE_NO_WINDOW = 0x08000000
GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x00000003
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
DIGCF_PRESENT = 0x02
DIGCF_DEVICEINTERFACE = 0x10
IOCTL_BATTERY_QUERY_TAG = 0x294040
IOCTL_BATTERY_QUERY_INFORMATION = 0x294044
GIB = 1024 ** 3
MIB = 1024 ** 2

SMBIOS_MEMORY_TYPES = {
    20: "DDR",
    21: "DDR2",
    22: "DDR2 FB-DIMM",
    24: "DDR3",
    26: "DDR4",
    27: "LPDDR",
    28: "LPDDR2",
    29: "LPDDR3",
    30: "LPDDR4",
    34: "DDR5",
    35: "LPDDR5",
}


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


class BATTERY_QUERY_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BatteryTag", wintypes.ULONG),
        ("InformationLevel", ctypes.c_int),
        ("AtRate", wintypes.LONG),
    ]


class BATTERY_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Capabilities", wintypes.ULONG),
        ("Technology", ctypes.c_ubyte),
        ("Reserved", ctypes.c_ubyte * 3),
        ("Chemistry", ctypes.c_ubyte * 4),
        ("DesignedCapacity", wintypes.ULONG),
        ("FullChargedCapacity", wintypes.ULONG),
        ("DefaultAlert1", wintypes.ULONG),
        ("DefaultAlert2", wintypes.ULONG),
        ("CriticalBias", wintypes.ULONG),
        ("CycleCount", wintypes.ULONG),
    ]


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


def _filetime_to_int(ft: wintypes.FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _read_system_times() -> Optional[tuple[int, int, int]]:
    """Return (idle, kernel, user) 100ns ticks via Win32 GetSystemTimes."""
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return (_filetime_to_int(idle), _filetime_to_int(kernel), _filetime_to_int(user))


def compute_cpu_percent_from_system_times(
    prev: tuple[int, int, int], cur: tuple[int, int, int]
) -> Optional[float]:
    """Compute % Processor Time from two GetSystemTimes (idle, kernel, user) snapshots."""
    d_idle = cur[0] - prev[0]
    d_kernel = cur[1] - prev[1]
    d_user = cur[2] - prev[2]
    d_total = d_kernel + d_user  # Win32 GetSystemTimes kernel already includes idle time
    if d_total <= 0:
        return None
    busy = max(0, d_total - max(0, d_idle))
    return max(0.0, min(100.0, (busy / d_total) * 100.0))


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    class _VALUE(ctypes.Union):
        _fields_ = [
            ("longValue", ctypes.c_long),
            ("doubleValue", ctypes.c_double),
            ("largeValue", ctypes.c_longlong),
            ("AnsiStringValue", ctypes.c_char_p),
            ("WideStringValue", ctypes.c_wchar_p),
        ]

    _fields_ = [
        ("CStatus", wintypes.DWORD),
        ("padding", wintypes.DWORD),
        ("value", _VALUE),
    ]


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", PDH_FMT_COUNTERVALUE)]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", wintypes.WCHAR * 128),
        ("VendorId", wintypes.UINT),
        ("DeviceId", wintypes.UINT),
        ("SubSysId", wintypes.UINT),
        ("Revision", wintypes.UINT),
        ("DedicatedVideoMemory", ctypes.c_size_t),
        ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("AdapterLuid", _LUID),
        ("Flags", wintypes.UINT),
    ]


_IID_IDXGIFACTORY1 = GUID(
    0x770AAE78,
    0xF26F,
    0x4DBA,
    (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
)

pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhOpenQueryW.restype = wintypes.DWORD
pdh.PdhAddEnglishCounterW.argtypes = [
    ctypes.c_void_p,
    wintypes.LPCWSTR,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]
pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
pdh.PdhCollectQueryData.restype = wintypes.DWORD
pdh.PdhGetFormattedCounterValue.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(PDH_FMT_COUNTERVALUE),
]
pdh.PdhGetFormattedCounterValue.restype = wintypes.DWORD
pdh.PdhGetFormattedCounterArrayW.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
pdh.PdhCloseQuery.restype = wintypes.DWORD


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", wintypes.LPWSTR),
    ]


class _SYSTEM_PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("NextEntryOffset", wintypes.ULONG),
        ("NumberOfThreads", wintypes.ULONG),
        ("WorkingSetPrivateSize", ctypes.c_int64),
        ("HardFaultCount", wintypes.ULONG),
        ("NumberOfThreadsHighWatermark", wintypes.ULONG),
        ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("ImageName", _UNICODE_STRING),
        ("BasePriority", wintypes.LONG),
        ("UniqueProcessId", ctypes.c_void_p),
        ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ("HandleCount", wintypes.ULONG),
        ("SessionId", wintypes.ULONG),
        ("UniqueProcessKey", ctypes.c_size_t),
        ("PeakVirtualSize", ctypes.c_size_t),
        ("VirtualSize", ctypes.c_size_t),
        ("PageFaultCount", wintypes.ULONG),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
    ]


def read_system_process_snapshot(
    buf: Optional[ctypes.Array[Any]] = None,
) -> tuple[Optional[list[tuple[int, str, int, int]]], Optional[ctypes.Array[Any]]]:
    """Read (pid, name, working_set_bytes, cpu_ticks_100ns) via NtQuerySystemInformation without admin."""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return None, buf
    size = len(buf) if buf is not None else 262144
    for _ in range(6):
        if buf is None or len(buf) < size:
            buf = (ctypes.c_ubyte * size)()
        ret = wintypes.ULONG(0)
        status = ntdll.NtQuerySystemInformation(
            SystemProcessInformation, buf, size, ctypes.byref(ret)
        )
        if (status & 0xFFFFFFFF) == STATUS_INFO_LENGTH_MISMATCH:
            size = min(64 * MIB, max(size * 2, int(ret.value) + 65536))
            continue
        if status != 0:
            return None, buf

        rows: list[tuple[int, str, int, int]] = []
        base = ctypes.addressof(buf)
        struct_sz = ctypes.sizeof(_SYSTEM_PROCESS_INFORMATION)
        off = 0
        while off + struct_sz <= size:
            spi = _SYSTEM_PROCESS_INFORMATION.from_address(base + off)
            pid = int(spi.UniqueProcessId or 0)
            name = (
                spi.ImageName.Buffer[: spi.ImageName.Length // 2]
                if spi.ImageName.Buffer and spi.ImageName.Length
                else ""
            )
            if pid == 4 and not name:
                name = "System"
            priv_bytes = max(0, int(spi.WorkingSetPrivateSize))
            rows.append(
                (
                    pid,
                    name,
                    priv_bytes,
                    int(spi.UserTime + spi.KernelTime),
                )
            )
            if spi.NextEntryOffset == 0:
                break
            off += spi.NextEntryOffset
        return rows, buf
    return None, buf


def query_system_process_names() -> dict[int, str]:
    """Return {pid: image_name} from NtQuerySystemInformation without admin rights."""
    rows, _ = read_system_process_snapshot()
    if not rows:
        return {}
    return {pid: name for pid, name, _, _ in rows if pid > 0 and name}


def _format_duration_hm(minutes: int) -> str:
    h, m = divmod(max(0, int(minutes)), 60)
    return f"{h}h {m}m" if h > 0 else f"{m}m"


def _get_volume_label(root_path: str) -> str:
    """Return Windows volume label for a drive root (e.g. 'C:\\')."""
    buf = ctypes.create_unicode_buffer(261)
    fs_buf = ctypes.create_unicode_buffer(261)
    ok = kernel32.GetVolumeInformationW(
        root_path, buf, len(buf), None, None, None, fs_buf, len(fs_buf)
    )
    if ok and buf.value:
        return buf.value
    return "Local Disk"


def _read_registry_hardware() -> dict[str, Any]:
    """Read CPU name, base MHz, system model, OS label, and disk bus hints from HKLM."""
    cpu_name = platform.processor() or "CPU"
    base_mhz: Optional[int] = None
    model_name = "Windows PC"
    disk_type = "Disk"

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        ) as key:
            raw_cpu, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            if isinstance(raw_cpu, str) and raw_cpu.strip():
                cpu_name = " ".join(raw_cpu.split())
            raw_mhz, _ = winreg.QueryValueEx(key, "~MHz")
            if isinstance(raw_mhz, int) and raw_mhz > 0:
                base_mhz = raw_mhz
    except OSError:
        pass

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\BIOS") as key:
            prod, _ = winreg.QueryValueEx(key, "SystemProductName")
            if isinstance(prod, str) and prod.strip():
                model_name = prod.split("_")[0].strip()
    except OSError:
        pass

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\Disk\Enum"
        ) as key:
            count, _ = winreg.QueryValueEx(key, "Count")
            hints: list[str] = []
            for idx in range(int(count)):
                val, _ = winreg.QueryValueEx(key, str(idx))
                if not isinstance(val, str):
                    continue
                upper = val.upper()
                if "NVME" in upper:
                    hints.append("NVMe")
                elif "SSD" in upper:
                    hints.append("SSD")
            if hints:
                disk_type = hints[0]
    except OSError:
        pass

    os_label = "Windows 11" if sys.getwindowsversion().build >= 22000 else "Windows"
    return {
        "cpu_name": cpu_name,
        "base_mhz": base_mhz,
        "model_name": model_name,
        "disk_type": disk_type,
        "os_label": os_label,
    }


def _query_battery_ioctl() -> Optional[tuple[int, int]]:
    """Try reading (DesignedCapacity, FullChargedCapacity) via SetupAPI without admin."""
    guid = GUID(
        0x72631E54,
        0x78A4,
        0x11D0,
        (ctypes.c_ubyte * 8)(0xBC, 0xF7, 0x00, 0xAA, 0x00, 0xB7, 0xB3, 0x2A),
    )
    hdev = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not hdev or hdev == ctypes.c_void_p(-1).value:
        return None

    invalid_handle = wintypes.HANDLE(-1).value
    try:
        ifd = SP_DEVICE_INTERFACE_DATA()
        ifd.cbSize = ctypes.sizeof(ifd)
        if not setupapi.SetupDiEnumDeviceInterfaces(
            ctypes.c_void_p(hdev), None, ctypes.byref(guid), 0, ctypes.byref(ifd)
        ):
            return None

        req = wintypes.DWORD(0)
        setupapi.SetupDiGetDeviceInterfaceDetailW(
            ctypes.c_void_p(hdev), ctypes.byref(ifd), None, 0, ctypes.byref(req), None
        )
        if req.value <= 4:
            return None

        buf = ctypes.create_string_buffer(req.value)
        ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        if not setupapi.SetupDiGetDeviceInterfaceDetailW(
            ctypes.c_void_p(hdev), ctypes.byref(ifd), buf, req.value, None, None
        ):
            return None

        dev_path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
        handle = kernel32.CreateFileW(
            dev_path, GENERIC_READ, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None
        )
        if handle == invalid_handle:
            return None

        try:
            wait_in = wintypes.ULONG(0)
            tag = wintypes.ULONG(0)
            br = wintypes.DWORD(0)
            if not kernel32.DeviceIoControl(
                handle, IOCTL_BATTERY_QUERY_TAG, ctypes.byref(wait_in), 4, ctypes.byref(tag), 4, ctypes.byref(br), None
            ) or tag.value == 0:
                return None

            bqi = BATTERY_QUERY_INFORMATION(tag.value, 0, 0)
            bi = BATTERY_INFORMATION()
            if not kernel32.DeviceIoControl(
                handle,
                IOCTL_BATTERY_QUERY_INFORMATION,
                ctypes.byref(bqi),
                ctypes.sizeof(bqi),
                ctypes.byref(bi),
                ctypes.sizeof(bi),
                ctypes.byref(br),
                None,
            ):
                return None

            if bi.DesignedCapacity > 0 and bi.FullChargedCapacity > 0:
                return int(bi.DesignedCapacity), int(bi.FullChargedCapacity)
            return None
        finally:
            kernel32.CloseHandle(handle)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(ctypes.c_void_p(hdev))


def enumerate_dxgi_gpus() -> list[dict[str, Any]]:
    """Enumerate all non-software hardware GPUs via dxgi.dll with LUID and DedicatedVideoMemory."""
    try:
        dxgi = ctypes.WinDLL("dxgi.dll")
    except OSError:
        return []
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long

    def _vtbl(obj_ptr: int, idx: int, res: Any, *args: Any) -> Any:
        vt = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(res, ctypes.c_void_p, *args)(vt[idx])

    factory = ctypes.c_void_p()
    if dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFACTORY1), ctypes.byref(factory)) != 0 or not factory.value:
        return []
    adapters: list[dict[str, Any]] = []
    try:
        enum_adapters1 = _vtbl(
            factory.value, 12, ctypes.c_long, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
        )
        idx = 0
        while True:
            adapter = ctypes.c_void_p()
            if enum_adapters1(factory.value, idx, ctypes.byref(adapter)) != 0 or not adapter.value:
                break
            try:
                get_desc1 = _vtbl(
                    adapter.value, 10, ctypes.c_long, ctypes.POINTER(_DXGI_ADAPTER_DESC1)
                )
                desc = _DXGI_ADAPTER_DESC1()
                if get_desc1(adapter.value, ctypes.byref(desc)) == 0:
                    is_software = bool(desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE)
                    name = str(desc.Description or "").strip()
                    if not is_software and "microsoft basic render" not in name.lower():
                        hi = desc.AdapterLuid.HighPart & 0xFFFFFFFF
                        lo = desc.AdapterLuid.LowPart & 0xFFFFFFFF
                        adapters.append(
                            {
                                "name": name or "GPU",
                                "vendor_id": int(desc.VendorId),
                                "luid": f"luid_0x{hi:08x}_0x{lo:08x}",
                                "vram_total_bytes": int(desc.DedicatedVideoMemory),
                            }
                        )
            finally:
                _vtbl(adapter.value, 2, wintypes.ULONG)(adapter.value)
            idx += 1
    except Exception:
        pass
    finally:
        if factory.value:
            try:
                _vtbl(factory.value, 2, wintypes.ULONG)(factory.value)
            except Exception:
                pass
    return adapters


def select_primary_gpu_adapter(adapters: Optional[list[dict[str, Any]]] = None) -> Optional[dict[str, Any]]:
    """Select the primary hardware GPU (preferring discrete GPU / NVIDIA / highest DedicatedVideoMemory)."""
    rows = enumerate_dxgi_gpus() if adapters is None else adapters
    if not rows:
        return None
    return max(
        rows,
        key=lambda g: (
            1 if int(g.get("vendor_id", 0)) == NVIDIA_VENDOR_ID else 0,
            int(g.get("vram_total_bytes", 0)),
        ),
    )


def get_nvidia_adapter_luid() -> Optional[str]:
    """Return the Windows PDH LUID prefix ('luid_0xXXXXXXXX_0xXXXXXXXX') for the NVIDIA GPU."""
    for g in enumerate_dxgi_gpus():
        if int(g.get("vendor_id", 0)) == NVIDIA_VENDOR_ID or "nvidia" in str(g.get("name", "")).lower():
            return str(g["luid"])
    return None


def _canonicalize_gpu_engine_type(raw_engtype: str) -> Optional[str]:
    low = raw_engtype.strip().lower()
    if not low:
        return None
    if low == "3d":
        return "3D"
    if low == "copy" or low.startswith("copy_"):
        return "Copy"
    if low == "videodecode" or low.startswith("videodecode_") or low == "video_decode":
        return "Video Decode"
    if low == "videoencode" or low.startswith("videoencode_") or low == "video_encode":
        return "Video Encode"
    if low == "compute" or low.startswith("compute_") or low == "cuda":
        return "Compute"
    return None


def aggregate_gpu_engine_utilization(
    samples: list[tuple[str, float]], target_luid: Optional[str]
) -> Optional[tuple[int, str]]:
    """Compute Task Manager-style highest engine-type total (0..100%) for target adapter LUID."""
    if not target_luid or not samples:
        return None
    luid_token = target_luid.lower()
    by_engine: dict[str, float] = {}
    matched_any = False

    for instance_name, val in samples:
        low = str(instance_name or "").lower()
        if luid_token not in low:
            continue
        idx = low.rfind("_engtype_")
        if idx < 0:
            continue
        matched_any = True
        canon = _canonicalize_gpu_engine_type(low[idx + 9 :])
        if canon is None:
            continue
        by_engine[canon] = by_engine.get(canon, 0.0) + max(0.0, float(val))

    if not matched_any or not by_engine:
        return None
    best_engine, best_val = max(by_engine.items(), key=lambda kv: kv[1])
    clamped = int(round(max(0.0, min(100.0, best_val))))
    return clamped, best_engine


def extract_gpu_dedicated_usage_bytes(
    samples: list[tuple[str, float]], target_luid: Optional[str]
) -> Optional[int]:
    """Extract Dedicated Usage bytes for the specified adapter LUID from PDH GPU Adapter Memory."""
    if not target_luid or not samples:
        return None
    luid_token = target_luid.lower()
    matched = False
    total = 0.0
    for instance_name, val in samples:
        low = str(instance_name or "").lower()
        if luid_token in low:
            matched = True
            total = max(total, max(0.0, float(val)))
    return int(round(total)) if matched else None


class _PdhMonitor:
    """Reads PhysicalDisk(_Total), CPU % Processor Performance, GPU Engine, and GPU Adapter Memory via pdh.dll."""

    def __init__(self, enable_gpu_engine: bool = True, prefer_nvidia_only: bool = False) -> None:
        self.query = ctypes.c_void_p()
        self.c_disk_time = ctypes.c_void_p()
        self.c_disk_read = ctypes.c_void_p()
        self.c_disk_write = ctypes.c_void_p()
        self.c_cpu_perf = ctypes.c_void_p()
        self.c_gpu_engine = ctypes.c_void_p()
        self.c_gpu_mem = ctypes.c_void_p()
        self.disk_available = False
        self.cpu_perf_available = False
        self.gpu_engine_available = False
        self.gpu_mem_available = False
        self._enable_gpu_engine = bool(enable_gpu_engine)
        self._prefer_nvidia_only = bool(prefer_nvidia_only)
        self._gpu_adapter: Optional[dict[str, Any]] = None
        self._gpu_luid: Optional[str] = self._resolve_target_luid() if self._enable_gpu_engine else None
        self._nvidia_luid: Optional[str] = self._gpu_luid
        self.last_gpu_mem_bytes: Optional[int] = None
        self._last_luid_refresh = time.monotonic()
        self._primed = False
        self._init_counters()

    def _resolve_target_luid(self) -> Optional[str]:
        if self._prefer_nvidia_only:
            luid = get_nvidia_adapter_luid()
            if luid:
                return luid
        adapter = select_primary_gpu_adapter()
        if adapter:
            self._gpu_adapter = adapter
            return str(adapter["luid"])
        return None

    def _init_counters(self) -> None:
        try:
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query)) != 0:
                return
            r1 = pdh.PdhAddEnglishCounterW(
                self.query, r"\PhysicalDisk(_Total)\% Idle Time", 0, ctypes.byref(self.c_disk_time)
            )
            r2 = pdh.PdhAddEnglishCounterW(
                self.query, r"\PhysicalDisk(_Total)\Disk Read Bytes/sec", 0, ctypes.byref(self.c_disk_read)
            )
            r3 = pdh.PdhAddEnglishCounterW(
                self.query, r"\PhysicalDisk(_Total)\Disk Write Bytes/sec", 0, ctypes.byref(self.c_disk_write)
            )
            r4 = pdh.PdhAddEnglishCounterW(
                self.query,
                r"\Processor Information(_Total)\% Processor Performance",
                0,
                ctypes.byref(self.c_cpu_perf),
            )
            r5 = 1
            r6 = 1
            if self._enable_gpu_engine:
                r5 = pdh.PdhAddEnglishCounterW(
                    self.query,
                    r"\GPU Engine(*)\Utilization Percentage",
                    0,
                    ctypes.byref(self.c_gpu_engine),
                )
                r6 = pdh.PdhAddEnglishCounterW(
                    self.query,
                    r"\GPU Adapter Memory(*)\Dedicated Usage",
                    0,
                    ctypes.byref(self.c_gpu_mem),
                )
            self.disk_available = r1 == 0 and r2 == 0 and r3 == 0
            self.cpu_perf_available = r4 == 0
            self.gpu_engine_available = self._enable_gpu_engine and (r5 == 0)
            self.gpu_mem_available = self._enable_gpu_engine and (r6 == 0)
            if self.disk_available or self.cpu_perf_available or self.gpu_engine_available or self.gpu_mem_available:
                pdh.PdhCollectQueryData(self.query)
            else:
                self.close()
        except Exception:
            self.disk_available = False
            self.cpu_perf_available = False
            self.gpu_engine_available = False
            self.gpu_mem_available = False

    def _read_counter_array(self, counter: ctypes.c_void_p) -> Optional[list[tuple[str, float]]]:
        if not counter.value:
            return None
        for _ in range(3):
            buf_size = wintypes.DWORD(0)
            item_count = wintypes.DWORD(0)
            st = pdh.PdhGetFormattedCounterArrayW(
                counter, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), None
            )
            if (st & 0xFFFFFFFF) != PDH_MORE_DATA or buf_size.value == 0:
                return None if st != 0 else []
            raw = (ctypes.c_ubyte * buf_size.value)()
            st2 = pdh.PdhGetFormattedCounterArrayW(
                counter, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), raw
            )
            if (st2 & 0xFFFFFFFF) == PDH_MORE_DATA:
                continue
            if st2 != 0:
                return None
            arr = ctypes.cast(raw, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
            out: list[tuple[str, float]] = []
            for i in range(item_count.value):
                item = arr[i]
                if item.szName and item.FmtValue.CStatus in (PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA):
                    out.append((item.szName, float(item.FmtValue.value.doubleValue)))
            return out
        return None

    def _read_gpu_engine_array(self) -> Optional[list[tuple[str, float]]]:
        if not self.gpu_engine_available:
            return None
        return self._read_counter_array(self.c_gpu_engine)

    def _read_gpu_mem_array(self) -> Optional[list[tuple[str, float]]]:
        if not self.gpu_mem_available:
            return None
        return self._read_counter_array(self.c_gpu_mem)

    def collect(
        self,
    ) -> tuple[Optional[tuple[float, float, float]], Optional[float], Optional[tuple[int, str]]]:
        """Collect counters and return (disk_tuple, cpu_perf, gpu_pdh_tuple); stores last_gpu_mem_bytes."""
        self.last_gpu_mem_bytes = None
        if not self.disk_available and not self.cpu_perf_available and not self.gpu_engine_available:
            return None, None, None
        if pdh.PdhCollectQueryData(self.query) != 0:
            self.close()
            self._init_counters()
            self._primed = False
            return None, None, None
        if not self._primed:
            self._primed = True
            return None, None, None

        disk_vals: Optional[tuple[float, float, float]] = None
        if self.disk_available:
            parsed: list[float] = []
            ok = True
            for counter in (self.c_disk_time, self.c_disk_read, self.c_disk_write):
                fmt = PDH_FMT_COUNTERVALUE()
                rc = pdh.PdhGetFormattedCounterValue(counter, PDH_FMT_DOUBLE, None, ctypes.byref(fmt))
                if rc != 0 or fmt.CStatus not in (PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA):
                    ok = False
                    break
                parsed.append(float(fmt.value.doubleValue))
            if ok:
                disk_vals = (
                    max(0.0, min(100.0, 100.0 - parsed[0])),
                    max(0.0, parsed[1] / MIB),
                    max(0.0, parsed[2] / MIB),
                )

        cpu_perf: Optional[float] = None
        if self.cpu_perf_available:
            fmt = PDH_FMT_COUNTERVALUE()
            rc = pdh.PdhGetFormattedCounterValue(self.c_cpu_perf, PDH_FMT_DOUBLE, None, ctypes.byref(fmt))
            if rc == 0 and fmt.CStatus in (PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA):
                val = float(fmt.value.doubleValue)
                if 5.0 <= val <= 300.0:
                    cpu_perf = val

        gpu_pdh: Optional[tuple[int, str]] = None
        if self.gpu_engine_available:
            cur_luid = getattr(self, "_gpu_luid", None) or getattr(self, "_nvidia_luid", None)
            now_mono = time.monotonic()
            if cur_luid is None or (now_mono - self._last_luid_refresh) >= 15.0:
                new_luid = self._resolve_target_luid()
                if new_luid:
                    cur_luid = new_luid
                    self._gpu_luid = new_luid
                    self._nvidia_luid = new_luid
                self._last_luid_refresh = now_mono

            samples = self._read_gpu_engine_array()
            if samples is not None:
                gpu_pdh = aggregate_gpu_engine_utilization(samples, cur_luid)
                if gpu_pdh is None and samples:
                    refreshed_luid = self._resolve_target_luid()
                    if refreshed_luid and refreshed_luid != cur_luid:
                        cur_luid = refreshed_luid
                        self._gpu_luid = refreshed_luid
                        self._nvidia_luid = refreshed_luid
                        self._last_luid_refresh = now_mono
                        gpu_pdh = aggregate_gpu_engine_utilization(samples, cur_luid)

            if getattr(self, "gpu_mem_available", False):
                mem_samples = self._read_gpu_mem_array()
                if mem_samples is not None:
                    self.last_gpu_mem_bytes = extract_gpu_dedicated_usage_bytes(mem_samples, cur_luid)

        return disk_vals, cpu_perf, gpu_pdh

    def close(self) -> None:
        if self.query:
            try:
                pdh.PdhCloseQuery(self.query)
            except Exception:
                pass
            self.query = ctypes.c_void_p()
        self.disk_available = False
        self.cpu_perf_available = False
        self.gpu_engine_available = False
        self.gpu_mem_available = False


class TelemetrySampler:
    """Samples live CPU, RAM, GPU, Disk, Battery, and Storage without admin or extra drivers."""

    @staticmethod
    def _create_logger() -> logging.Logger:
        logger = logging.getLogger("winstance.telemetry")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if logger.handlers:
            return logger
        # Attach rotating file log only in frozen build or explicit data-dir test override
        env_dir = (
            os.environ.get("WINSTANCE_DATA_DIR", "").strip()
            or os.environ.get("LAPTOP_MANAGER_DATA_DIR", "").strip()
        )
        base_dir: Optional[Path] = None
        if env_dir:
            base_dir = Path(env_dir)
        elif getattr(sys, "frozen", False):
            local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            base_dir = Path(local_app) / "WinStance"
        if base_dir is not None:
            try:
                log_dir = base_dir / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    log_dir / "telemetry.log",
                    maxBytes=512 * 1024,
                    backupCount=2,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
                logger.addHandler(handler)
            except OSError:
                pass
        return logger

    def __init__(self, history_seconds: int = 60) -> None:
        self._logger = self._create_logger()
        self._error_last_logged: dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_lock = threading.Lock()
        self._paused = False
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._thread: Optional[threading.Thread] = None
        self._slow_thread: Optional[threading.Thread] = None

        self._cpu_hist: deque[float] = deque(maxlen=history_seconds)
        self._ram_hist: deque[float] = deque(maxlen=history_seconds)
        self._gpu_hist: deque[float] = deque(maxlen=history_seconds)
        self._disk_hist: deque[float] = deque(maxlen=history_seconds)
        self._net_down_hist: deque[float] = deque(maxlen=history_seconds)
        self._net_up_hist: deque[float] = deque(maxlen=history_seconds)

        self._hw_info = _read_registry_hardware()
        self._ram_type: Optional[str] = None
        self._disk_type: str = self._hw_info["disk_type"]

        self._nvml_ready = False
        self._gpu_handle: Any = None
        self._gpu_name = "GPU"
        self._dxgi_gpu_cache: Optional[dict[str, Any]] = select_primary_gpu_adapter()
        self._last_dxgi_ts = time.monotonic()

        self._pdh = _PdhMonitor()
        self._prev_disk_io = self._safe_psutil_disk_io()
        self._prev_disk_ts = time.monotonic()
        self._prev_net_io = self._safe_psutil_net_io()
        self._prev_net_pernic = self._safe_psutil_net_pernic()
        self._prev_net_ts = time.monotonic()
        self._net_stats_cache: Optional[dict[str, Any]] = self._safe_psutil_net_if_stats()
        self._net_adapter_cache = "Network"
        self._last_net_nic_ts = 0.0

        self._cpu_temp_str = "Not available"
        self._battery_health_str = "Not available"
        self._drives_cache: list[dict[str, Any]] = []
        self._last_drives_ts = 0.0
        self._proc_cache: dict[int, psutil.Process] = {}
        self._proc_cpu_prev: dict[int, tuple[int, float]] = {}
        self._spi_buf: Any = None
        self._top_procs_cache: dict[str, list[dict[str, Any]]] = {"by_cpu": [], "by_memory": []}
        self._last_procs_ts = 0.0
        self._own_pid = os.getpid()

        self._latest_snapshot: dict[str, Any] = {}

        self._prev_cpu_times: Optional[tuple[int, int, int]] = _read_system_times()
        self._init_nvml()
        self._refresh_slow_hardware()
        self._sample_once()

    def _log_error(
        self,
        key: str,
        message: str,
        exc: Optional[BaseException] = None,
        cooldown_sec: float = 60.0,
    ) -> None:
        now = time.monotonic()
        last = self._error_last_logged.get(key, -1e9)
        if cooldown_sec > 0.0 and (now - last) < cooldown_sec:
            return
        self._error_last_logged[key] = now
        if exc is not None:
            self._logger.warning("%s: %s: %s", message, type(exc).__name__, exc)
        else:
            self._logger.warning("%s", message)

    def _init_nvml(self) -> None:
        if pynvml is None:
            return
        try:
            pynvml.nvmlInit()
            self._gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            raw_name = pynvml.nvmlDeviceGetName(self._gpu_handle)
            self._gpu_name = (
                raw_name.decode("utf-8", errors="replace") if isinstance(raw_name, bytes) else str(raw_name)
            )
            self._nvml_ready = True
        except Exception as exc:
            self._nvml_ready = False
            self._gpu_handle = None
            self._log_error("nvml_init", "NVML initialization unavailable", exc, cooldown_sec=300.0)

    @staticmethod
    def _safe_psutil_disk_io() -> Any:
        try:
            return psutil.disk_io_counters()
        except Exception:
            return None

    @staticmethod
    def _safe_psutil_net_io() -> Any:
        try:
            return psutil.net_io_counters()
        except Exception:
            return None

    @staticmethod
    def _safe_psutil_net_pernic() -> Optional[dict[str, Any]]:
        try:
            data = psutil.net_io_counters(pernic=True)
            return dict(data) if data else None
        except Exception:
            return None

    @staticmethod
    def _safe_psutil_net_if_stats() -> Optional[dict[str, Any]]:
        try:
            data = psutil.net_if_stats()
            return dict(data) if data else None
        except Exception:
            return None

    @staticmethod
    def _is_virtual_nic(name: str) -> bool:
        low = name.lower()
        return "loopback" in low or "vethernet" in low or "isatap" in low or "teredo" in low

    def _detect_active_net_adapter(
        self,
        stats: Optional[dict[str, Any]] = None,
        pernic: Optional[dict[str, Any]] = None,
    ) -> str:
        try:
            st_map = stats if stats is not None else (self._safe_psutil_net_if_stats() or {})
            nic_map = pernic if pernic is not None else (self._safe_psutil_net_pernic() or {})
            best_name = "Network"
            best_bytes = -1
            for name, cnt in nic_map.items():
                if self._is_virtual_nic(name):
                    continue
                st = st_map.get(name)
                if st is not None and not st.isup:
                    continue
                tot = (int(cnt.bytes_recv) + int(cnt.bytes_sent)) if cnt else 0
                if tot > best_bytes:
                    best_bytes = tot
                    best_name = name
            return best_name
        except Exception:
            return "Network"

    def _read_network_activity(self) -> tuple[float, float, str]:
        """Return (down_mbps, up_mbps, adapter_name) matching the counted adapter(s)."""
        now = time.monotonic()
        dt = max(0.05, now - self._prev_net_ts)

        pernic = self._safe_psutil_net_pernic()
        if pernic is not None:
            if self._net_stats_cache is None or (now - self._last_net_nic_ts) >= 5.0:
                self._net_stats_cache = self._safe_psutil_net_if_stats()
                self._net_adapter_cache = self._detect_active_net_adapter(self._net_stats_cache, pernic)
                self._last_net_nic_ts = now

            st_map = self._net_stats_cache or {}
            candidates = [
                name
                for name in pernic
                if not self._is_virtual_nic(name)
                and (not st_map or (name in st_map and st_map[name].isup))
            ]
            if not candidates:
                candidates = [name for name in pernic if not self._is_virtual_nic(name)]

            down_mbps = 0.0
            up_mbps = 0.0
            adapter = self._net_adapter_cache or "Network"

            if self._prev_net_pernic is not None and candidates:
                active_deltas: list[tuple[str, int, int]] = []
                for name in candidates:
                    cur_c = pernic.get(name)
                    prev_c = self._prev_net_pernic.get(name)
                    if cur_c is None or prev_c is None:
                        continue
                    r_d = max(0, int(cur_c.bytes_recv) - int(prev_c.bytes_recv))
                    s_d = max(0, int(cur_c.bytes_sent) - int(prev_c.bytes_sent))
                    if (r_d + s_d) > 0:
                        active_deltas.append((name, r_d, s_d))

                if len(active_deltas) == 1:
                    adapter, r_tot, s_tot = active_deltas[0]
                    self._net_adapter_cache = adapter
                    down_mbps = round((r_tot * 8.0) / (dt * 1_000_000.0), 1)
                    up_mbps = round((s_tot * 8.0) / (dt * 1_000_000.0), 1)
                elif len(active_deltas) > 1:
                    r_tot = sum(item[1] for item in active_deltas)
                    s_tot = sum(item[2] for item in active_deltas)
                    adapter = f"All active ({len(active_deltas)})"
                    down_mbps = round((r_tot * 8.0) / (dt * 1_000_000.0), 1)
                    up_mbps = round((s_tot * 8.0) / (dt * 1_000_000.0), 1)

            self._prev_net_pernic = pernic
            self._prev_net_ts = now
            return down_mbps, up_mbps, adapter

        # Fallback to system-wide aggregate only when per-NIC counters are unavailable
        if (now - self._last_net_nic_ts) >= 5.0:
            self._net_adapter_cache = self._detect_active_net_adapter()
            self._last_net_nic_ts = now

        cur = self._safe_psutil_net_io()
        down_mbps = 0.0
        up_mbps = 0.0
        if cur is not None and self._prev_net_io is not None:
            recv_delta = max(0, int(cur.bytes_recv) - int(self._prev_net_io.bytes_recv))
            sent_delta = max(0, int(cur.bytes_sent) - int(self._prev_net_io.bytes_sent))
            down_mbps = round((recv_delta * 8.0) / (dt * 1_000_000.0), 1)
            up_mbps = round((sent_delta * 8.0) / (dt * 1_000_000.0), 1)
        if cur is not None:
            self._prev_net_io = cur
        self._prev_net_ts = now
        return down_mbps, up_mbps, self._net_adapter_cache

    def _read_gpu(
        self,
        pdh_gpu_pct: Optional[tuple[int, str]] = None,
        pdh_gpu_mem_bytes: Optional[int] = None,
    ) -> dict[str, Any]:
        if not self._nvml_ready:
            self._init_nvml()
        if not self._nvml_ready or self._gpu_handle is None or pynvml is None:
            now_m = time.monotonic()
            if self._dxgi_gpu_cache is None or (now_m - self._last_dxgi_ts) >= 30.0:
                self._dxgi_gpu_cache = select_primary_gpu_adapter()
                self._last_dxgi_ts = now_m
            adapter = self._dxgi_gpu_cache
            if adapter is not None:
                vram_tot = round(max(0, int(adapter.get("vram_total_bytes") or 0)) / GIB, 1)
                vram_used = (
                    round(max(0, int(pdh_gpu_mem_bytes)) / GIB, 1)
                    if pdh_gpu_mem_bytes is not None
                    else None
                )
                if pdh_gpu_pct is not None:
                    pct: Optional[int] = max(0, min(100, int(pdh_gpu_pct[0])))
                    pct_src = "pdh"
                    pct_tip = "Busiest GPU engine, like Task Manager"
                else:
                    pct = None
                    pct_src = "dxgi"
                    pct_tip = "Windows GPU performance counters unavailable"
                return {
                    "available": True,
                    "name": str(adapter.get("name") or "GPU"),
                    "pct": pct,
                    "pct_source": pct_src,
                    "pct_tooltip": pct_tip,
                    "vram_used_gb": vram_used,
                    "vram_total_gb": vram_tot,
                    "temp": "Not available",
                    "clock_mhz": None,
                }
            return {
                "available": False,
                "name": "GPU",
                "pct": 0,
                "pct_source": "none",
                "pct_tooltip": "No hardware GPU detected",
                "vram_used_gb": 0.0,
                "vram_total_gb": 0.0,
                "temp": "Not available",
                "clock_mhz": None,
            }

        nvml_pct = 0
        vram_used = 0.0
        vram_total = 0.0
        temp_str = "Not available"
        clock_mhz: Optional[int] = None

        try:
            nvml_pct = int(max(0, min(100, pynvml.nvmlDeviceGetUtilizationRates(self._gpu_handle).gpu)))
        except Exception:
            pass
        try:
            v2 = getattr(pynvml, "nvmlMemory_v2", None)
            if v2 is not None:
                try:
                    mem = pynvml.nvmlDeviceGetMemoryInfo(self._gpu_handle, version=v2)
                except Exception:
                    mem = pynvml.nvmlDeviceGetMemoryInfo(self._gpu_handle)
            else:
                mem = pynvml.nvmlDeviceGetMemoryInfo(self._gpu_handle)
            vram_used = round(mem.used / GIB, 1)
            vram_total = round(mem.total / GIB, 1)
        except Exception:
            pass
        try:
            temp_c = pynvml.nvmlDeviceGetTemperature(self._gpu_handle, pynvml.NVML_TEMPERATURE_GPU)
            temp_str = f"{int(temp_c)} °C"
        except Exception:
            temp_str = "Not available"
        try:
            clock_mhz = int(pynvml.nvmlDeviceGetClockInfo(self._gpu_handle, pynvml.NVML_CLOCK_GRAPHICS))
        except Exception:
            clock_mhz = None

        if pdh_gpu_pct is not None:
            pct = max(0, min(100, int(pdh_gpu_pct[0])))
            pct_source = "pdh"
            pct_tooltip = "Busiest GPU engine, like Task Manager"
        else:
            pct = nvml_pct
            pct_source = "nvml"
            pct_tooltip = "NVML fallback (Windows GPU counters unavailable)"

        return {
            "available": True,
            "name": self._gpu_name,
            "pct": pct,
            "pct_source": pct_source,
            "pct_tooltip": pct_tooltip,
            "vram_used_gb": vram_used,
            "vram_total_gb": vram_total,
            "temp": temp_str,
            "clock_mhz": clock_mhz,
        }

    def _read_disk_activity(self, pdh_disk: Optional[tuple[float, float, float]]) -> tuple[float, float, float]:
        if pdh_disk is not None:
            return pdh_disk

        now = time.monotonic()
        cur = self._safe_psutil_disk_io()
        dt = max(0.1, now - self._prev_disk_ts)
        if cur is not None and self._prev_disk_io is not None:
            read_mbps = max(0.0, (cur.read_bytes - self._prev_disk_io.read_bytes) / dt / MIB)
            write_mbps = max(0.0, (cur.write_bytes - self._prev_disk_io.write_bytes) / dt / MIB)
            busy_ms = max(
                0,
                (getattr(cur, "read_time", 0) - getattr(self._prev_disk_io, "read_time", 0))
                + (getattr(cur, "write_time", 0) - getattr(self._prev_disk_io, "write_time", 0)),
            )
            active_pct = max(0.0, min(100.0, (busy_ms / (dt * 1000.0)) * 100.0))
            self._prev_disk_io = cur
            self._prev_disk_ts = now
            return active_pct, read_mbps, write_mbps

        self._prev_disk_io = cur
        self._prev_disk_ts = now
        return 0.0, 0.0, 0.0

    @staticmethod
    def _read_battery_status() -> dict[str, Any]:
        ps = psutil.sensors_battery()
        win_status = SYSTEM_POWER_STATUS()
        has_win = bool(kernel32.GetSystemPowerStatus(ctypes.byref(win_status)))

        if ps is None and (
            not has_win or (win_status.BatteryFlag & 128) or win_status.BatteryFlag == 255
        ):
            return {"pct": None, "state": "No battery detected"}

        if ps is not None:
            pct = int(round(ps.percent))
            plugged = bool(ps.power_plugged)
            secs_left = ps.secsleft
        else:
            pct = int(win_status.BatteryLifePercent) if win_status.BatteryLifePercent <= 100 else None
            plugged = win_status.ACLineStatus == 1
            secs_left = int(win_status.BatteryLifeTime) if win_status.BatteryLifeTime != 0xFFFFFFFF else -1

        if plugged:
            if has_win and (win_status.BatteryFlag & 8):
                state = "Plugged in · Charging"
            elif pct is not None and pct >= 99:
                state = "Plugged in · Full"
            else:
                state = "Plugged in"
        else:
            if secs_left and secs_left > 0:
                state = f"On battery · {_format_duration_hm(secs_left // 60)} left"
            else:
                state = "On battery"

        return {"pct": pct, "state": state}

    def _refresh_slow_hardware(self) -> None:
        """Query battery health (IOCTL -> unprivileged WMI), CPU temp, RAM type, and disk type."""
        ioctl_caps = _query_battery_ioctl()
        if ioctl_caps is not None:
            design, full = ioctl_caps
            pct = min(100, round((full / design) * 100))
            self._battery_health_str = f"{pct}% ({full / 1000:.1f} / {design / 1000:.1f} Wh)"
        else:
            self._battery_health_str = "Not available"

        ps_script = (
            "$res = @{}; "
            "try { "
            "  $s = Get-CimInstance -Namespace root\\wmi -ClassName BatteryStaticData -ErrorAction Stop | Select-Object -First 1; "
            "  $f = Get-CimInstance -Namespace root\\wmi -ClassName BatteryFullChargedCapacity -ErrorAction Stop | Select-Object -First 1; "
            "  if ($s.DesignedCapacity -gt 0 -and $f.FullChargedCapacity -gt 0) { "
            "    $res.bat_design = [int]$s.DesignedCapacity; $res.bat_full = [int]$f.FullChargedCapacity "
            "  } "
            "} catch {}; "
            "try { "
            "  $tz = Get-CimInstance -Namespace root\\wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop | Select-Object -First 1; "
            "  if ($tz.CurrentTemperature -gt 2732) { $res.cpu_c = [math]::Round(($tz.CurrentTemperature - 2732) / 10.0, 0) } "
            "} catch {}; "
            "try { "
            "  $mem = Get-CimInstance -Namespace root\\cimv2 -ClassName Win32_PhysicalMemory -ErrorAction Stop | Select-Object -First 1; "
            "  if ($mem.SMBIOSMemoryType -gt 0) { $res.mem_type = [int]$mem.SMBIOSMemoryType } "
            "} catch {}; "
            "try { "
            "  $d = Get-CimInstance -Namespace root\\microsoft\\windows\\storage -ClassName MSFT_PhysicalDisk -ErrorAction Stop | Select-Object -First 1; "
            "  if ($d) { $res.bus_type = [int]$d.BusType; $res.media_type = [int]$d.MediaType } "
            "} catch {}; "
            "$res | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                if isinstance(data, dict):
                    if ioctl_caps is None:
                        design = data.get("bat_design")
                        full = data.get("bat_full")
                        if (
                            isinstance(design, (int, float))
                            and isinstance(full, (int, float))
                            and design > 0
                            and full > 0
                        ):
                            pct = min(100, round((full / design) * 100))
                            self._battery_health_str = f"{pct}% ({full / 1000:.1f} / {design / 1000:.1f} Wh)"

                    cpu_c = data.get("cpu_c")
                    if isinstance(cpu_c, (int, float)) and 15 <= cpu_c <= 115:
                        self._cpu_temp_str = f"{int(round(cpu_c))} °C"
                    else:
                        self._cpu_temp_str = "Not available"

                    mem_code = data.get("mem_type")
                    if isinstance(mem_code, int) and mem_code in SMBIOS_MEMORY_TYPES:
                        self._ram_type = SMBIOS_MEMORY_TYPES[mem_code]

                    bus_type = data.get("bus_type")
                    media_type = data.get("media_type")
                    if bus_type == 17:
                        self._disk_type = "NVMe SSD"
                    elif media_type == 4:
                        self._disk_type = "SSD"
                    elif media_type == 3:
                        self._disk_type = "HDD"
                    return
        except Exception as exc:
            self._log_error("slow_hw", "Slow hardware telemetry query failed", exc)

        self._cpu_temp_str = "Not available"

    @staticmethod
    def _read_storage_drives() -> list[dict[str, Any]]:
        drives: list[dict[str, Any]] = []
        seen_mounts: set[str] = set()
        for part in psutil.disk_partitions(all=False):
            if "cdrom" in part.opts.lower() or not part.fstype:
                continue
            mount = part.mountpoint
            if mount in seen_mounts:
                continue
            seen_mounts.add(mount)
            try:
                usage = psutil.disk_usage(mount)
            except OSError:
                continue

            drives.append(
                {
                    "letter": mount.rstrip("\\"),
                    "label": _get_volume_label(mount),
                    "fs": part.fstype,
                    "total_gb": round(usage.total / GIB, 1),
                    "used_gb": round(usage.used / GIB, 1),
                    "free_gb": round(usage.free / GIB, 1),
                    "used_pct": round(usage.percent, 1),
                }
            )
        return drives

    def _resolve_cpu_clock_display(self, pdh_cpu_perf: Optional[float]) -> str:
        freq = psutil.cpu_freq()
        base_mhz = (freq.max if freq and freq.max else None) or (
            freq.current if freq and freq.current else None
        ) or self._hw_info["base_mhz"]

        if pdh_cpu_perf is not None and base_mhz:
            live_ghz = (base_mhz / 1000.0) * (pdh_cpu_perf / 100.0)
            return f"{live_ghz:.2f} GHz"
        if base_mhz:
            return f"{base_mhz / 1000.0:.2f} GHz Base clock"
        return "Base clock unavailable"

    def _query_processes_snapshot(self) -> Optional[list[tuple[int, str, int, int]]]:
        """Read (pid, name, working_set_bytes, cpu_ticks_100ns) in one NtQuerySystemInformation call (~5ms)."""
        rows, self._spi_buf = read_system_process_snapshot(self._spi_buf)
        return rows

    def _map_process_display_name(self, pid: int, name: str) -> str:
        if pid == self._own_pid:
            return "WinStance"
        if name.lower() in ("memcompression", "memory compression"):
            return "Memory Compression"
        return name

    def _read_top_processes(self, limit: int = 10) -> dict[str, list[dict[str, Any]]]:
        """Return view-only top processes by CPU% and Memory MB (never terminates processes)."""
        logical_cpus = max(1, psutil.cpu_count(logical=True) or 1)
        now_mono = time.monotonic()
        rows: list[dict[str, Any]] = []

        snapshot = self._query_processes_snapshot()
        if snapshot is not None:
            active_pids: set[int] = set()
            for pid, name, rss_bytes, ticks in snapshot:
                if pid == 0 or not name or name.lower() in ("system idle process", "idle"):
                    continue
                active_pids.add(pid)
                prev = self._proc_cpu_prev.get(pid)
                self._proc_cpu_prev[pid] = (ticks, now_mono)
                cpu_pct = 0.0
                if prev is not None:
                    prev_ticks, prev_mono = prev
                    dt = now_mono - prev_mono
                    if dt > 0.05 and ticks >= prev_ticks:
                        raw_pct = ((ticks - prev_ticks) / (dt * 1e7 * logical_cpus)) * 100.0
                        cpu_pct = min(100.0, max(0.0, raw_pct))
                rows.append(
                    {
                        "name": self._map_process_display_name(pid, name),
                        "cpu_pct": round(cpu_pct, 1),
                        "mem_mb": round(rss_bytes / MIB, 1),
                    }
                )
            for stale_pid in [p for p in self._proc_cpu_prev if p not in active_pids]:
                self._proc_cpu_prev.pop(stale_pid, None)
        else:
            active_pids = set()
            for proc in psutil.process_iter(["pid", "name", "memory_info"]):
                pid = proc.pid
                if pid == 0:
                    continue
                name = proc.info.get("name") or ("System" if pid == 4 else "")
                if not name or name.lower() in ("system idle process", "idle"):
                    continue
                active_pids.add(pid)
                cached = self._proc_cache.get(pid)
                if cached is None:
                    cached = proc
                    self._proc_cache[pid] = cached
                    try:
                        cached.cpu_percent(interval=None)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                    cpu_pct = 0.0
                else:
                    try:
                        raw_cpu = cached.cpu_percent(interval=None)
                        cpu_pct = min(100.0, max(0.0, raw_cpu / logical_cpus))
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                mem_info = proc.info.get("memory_info")
                mem_mb = round((mem_info.rss / MIB) if mem_info else 0.0, 1)
                rows.append(
                    {
                        "name": self._map_process_display_name(pid, name),
                        "cpu_pct": round(cpu_pct, 1),
                        "mem_mb": mem_mb,
                    }
                )
            for stale_pid in [p for p in self._proc_cache if p not in active_pids]:
                self._proc_cache.pop(stale_pid, None)

        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = row["name"]
            bucket = grouped.get(key)
            if bucket is None:
                grouped[key] = {
                    "base_name": key,
                    "count": 1,
                    "cpu_pct": float(row["cpu_pct"]),
                    "mem_mb": float(row["mem_mb"]),
                }
            else:
                bucket["count"] += 1
                bucket["cpu_pct"] += float(row["cpu_pct"])
                bucket["mem_mb"] += float(row["mem_mb"])

        aggregated: list[dict[str, Any]] = []
        for entry in grouped.values():
            count = int(entry["count"])
            display = f"{entry['base_name']} ({count})" if count > 1 else entry["base_name"]
            aggregated.append(
                {
                    "name": display,
                    "count": count,
                    "cpu_pct": round(min(100.0, entry["cpu_pct"]), 1),
                    "mem_mb": round(entry["mem_mb"], 1),
                }
            )

        by_cpu = sorted(aggregated, key=lambda r: (r["cpu_pct"], r["mem_mb"]), reverse=True)[:limit]
        by_mem = sorted(aggregated, key=lambda r: (r["mem_mb"], r["cpu_pct"]), reverse=True)[:limit]
        return {"by_cpu": by_cpu, "by_memory": by_mem}

    def _read_cpu_percent(self) -> float:
        """Compute total CPU% from Win32 GetSystemTimes deltas (matches % Processor Time)."""
        cur = _read_system_times()
        if cur is not None and self._prev_cpu_times is not None:
            pct = compute_cpu_percent_from_system_times(self._prev_cpu_times, cur)
            if pct is not None:
                self._prev_cpu_times = cur
                return pct
            return 0.0
        if cur is not None:
            self._prev_cpu_times = cur
            return 0.0
        return float(psutil.cpu_percent(interval=None))

    def _sample_once(self) -> None:
        cpu_pct = round(self._read_cpu_percent())
        phys_cores = psutil.cpu_count(logical=False) or 0
        log_cores = psutil.cpu_count(logical=True) or 0
        cpu_cores = f"{phys_cores}C / {log_cores}T" if phys_cores else f"{log_cores}T"

        pdh_disk, pdh_cpu_perf, pdh_gpu = self._pdh.collect()
        pdh_gpu_mem = getattr(self._pdh, "last_gpu_mem_bytes", None)
        cpu_clock_label = self._resolve_cpu_clock_display(pdh_cpu_perf)

        vm = psutil.virtual_memory()
        ram_pct = round(vm.percent)
        ram_used_gb = round(vm.used / GIB, 1)
        ram_total_gb = round(vm.total / GIB, 1)
        ram_label = f"{round(ram_total_gb)} GB {self._ram_type}" if self._ram_type else f"{round(ram_total_gb)} GB RAM"

        gpu = self._read_gpu(pdh_gpu, pdh_gpu_mem)
        disk_active, read_mbps, write_mbps = self._read_disk_activity(pdh_disk)
        disk_pct = round(disk_active)
        net_down_mbps, net_up_mbps, net_adapter = self._read_network_activity()

        bat = self._read_battery_status()
        uptime_min = max(0, int((time.time() - psutil.boot_time()) // 60))

        now_mono = time.monotonic()
        if not self._drives_cache or (now_mono - self._last_drives_ts) >= 15.0:
            self._drives_cache = self._read_storage_drives()
            self._last_drives_ts = now_mono

        if (now_mono - self._last_procs_ts) >= 2.0:
            self._top_procs_cache = self._read_top_processes(limit=10)
            self._last_procs_ts = now_mono

        drives = self._drives_cache
        primary = next((d for d in drives if d["letter"].upper() == "C:"), None) or (
            drives[0]
            if drives
            else {"letter": "C:", "free_gb": 0.0, "used_gb": 0.0, "total_gb": 0.0, "used_pct": 0.0}
        )

        with self._lock:
            self._cpu_hist.append(cpu_pct)
            self._ram_hist.append(ram_pct)
            self._gpu_hist.append(int(gpu["pct"]) if gpu["pct"] is not None else 0)
            self._disk_hist.append(disk_pct)
            self._net_down_hist.append(net_down_mbps)
            self._net_up_hist.append(net_up_mbps)

            self._latest_snapshot = {
                "device": {
                    "model": self._hw_info["model_name"],
                    "cpu": self._hw_info["cpu_name"],
                    "gpu": gpu["name"],
                    "ram": ram_label,
                    "os": self._hw_info["os_label"],
                },
                "overview": {
                    "cpu_pct": cpu_pct,
                    "ram_pct": ram_pct,
                    "ram_used_gb": ram_used_gb,
                    "ram_total_gb": ram_total_gb,
                    "gpu_available": gpu["available"],
                    "gpu_pct": gpu["pct"],
                    "gpu_pct_source": gpu["pct_source"],
                    "gpu_pct_tooltip": gpu["pct_tooltip"],
                    "gpu_vram_gb": gpu["vram_used_gb"],
                    "gpu_vram_total_gb": gpu["vram_total_gb"],
                    "disk_pct": disk_pct,
                    "disk_type": self._disk_type,
                    "net_down_mbps": net_down_mbps,
                    "net_up_mbps": net_up_mbps,
                    "net_adapter": net_adapter,
                    "cpu_temp": self._cpu_temp_str,
                    "gpu_temp": gpu["temp"],
                    "battery_pct": bat["pct"],
                    "battery_state": bat["state"],
                    "battery_health": self._battery_health_str,
                    "uptime_today_min": uptime_min,
                    "top_processes": self._top_procs_cache,
                    "primary_drive": {
                        "letter": primary["letter"],
                        "free_gb": round(primary["free_gb"]),
                        "used_gb": round(primary["used_gb"]),
                        "total_gb": round(primary["total_gb"]),
                        "used_pct": primary["used_pct"],
                    },
                },
                "performance": {
                    "window_label": "Last 60 seconds",
                    "cpu_history": list(self._cpu_hist),
                    "ram_history": list(self._ram_hist),
                    "gpu_history": list(self._gpu_hist),
                    "disk_history": list(self._disk_hist),
                    "net_down_history": list(self._net_down_hist),
                    "net_up_history": list(self._net_up_hist),
                    "cpu_clock_label": cpu_clock_label,
                    "cpu_cores": cpu_cores,
                    "ram_type_label": self._ram_type or "System Memory",
                    "gpu_available": gpu["available"],
                    "gpu_pct_source": gpu["pct_source"],
                    "gpu_pct_tooltip": gpu["pct_tooltip"],
                    "gpu_clock_mhz": gpu["clock_mhz"],
                    "gpu_name": gpu["name"],
                    "disk_type": self._disk_type,
                    "disk_read_mbps": round(read_mbps, 1),
                    "disk_write_mbps": round(write_mbps, 1),
                    "net_down_mbps": net_down_mbps,
                    "net_up_mbps": net_up_mbps,
                    "net_adapter": net_adapter,
                },
                "storage": {
                    "drives": drives,
                },
            }

    def _reset_delta_baselines(self) -> None:
        """Re-anchor delta counters after a tray/minimized pause to prevent stale spikes."""
        now = time.monotonic()
        self._prev_cpu_times = _read_system_times()
        self._prev_disk_io = self._safe_psutil_disk_io()
        self._prev_disk_ts = now
        self._prev_net_io = self._safe_psutil_net_io()
        self._prev_net_pernic = self._safe_psutil_net_pernic()
        self._prev_net_ts = now
        self._proc_cpu_prev.clear()
        if getattr(self._pdh, "query", None):
            try:
                self._pdh.collect()
            except Exception as exc:
                self._log_error("pdh_reset", "PDH re-prime error after resume", exc)

    def set_paused(self, paused: bool) -> None:
        """Pause or resume background hardware sampling (e.g. while hidden to tray)."""
        new_state = bool(paused)
        with self._pause_lock:
            if new_state == self._paused:
                return
            self._paused = new_state
            if new_state:
                self._resume_event.clear()
            else:
                self._reset_delta_baselines()
                self._resume_event.set()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._paused:
                self._resume_event.wait()
                continue
            if self._stop_event.wait(1.0):
                break
            if self._paused:
                continue
            try:
                self._sample_once()
            except Exception as exc:
                self._log_error("run_loop", "Telemetry sampling step failed", exc)

    def _run_slow_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._paused:
                self._resume_event.wait()
                continue
            if self._stop_event.wait(30.0):
                break
            if self._paused:
                continue
            try:
                self._refresh_slow_hardware()
            except Exception as exc:
                self._log_error("slow_loop", "Slow hardware refresh step failed", exc)

    def start(self) -> None:
        """Start background 1s telemetry sampling and 30s hardware/WMI refresh threads."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="TelemetrySampler")
        self._thread.start()
        self._slow_thread = threading.Thread(
            target=self._run_slow_loop, daemon=True, name="HardwareSlowSampler"
        )
        self._slow_thread.start()

    def stop(self) -> None:
        """Stop background sampling threads, join them, and release PDH/NVML handles."""
        self._stop_event.set()
        self._resume_event.set()
        cur_thread = threading.current_thread()
        for t in (self._thread, self._slow_thread):
            if t is not None and t is not cur_thread and t.is_alive():
                t.join(timeout=2.5)
        self._thread = None
        self._slow_thread = None
        self._pdh.close()
        if self._nvml_ready and pynvml is not None:
            try:
                pynvml.nvmlShutdown()
            except Exception as exc:
                self._log_error("nvml_shutdown", "NVML shutdown error", exc, cooldown_sec=0.0)
            self._nvml_ready = False

    def get_snapshot(self) -> dict[str, Any]:
        """Return the latest thread-safe telemetry snapshot."""
        with self._lock:
            return dict(self._latest_snapshot)
