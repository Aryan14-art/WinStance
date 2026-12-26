"""Sample data for Stage 1 UI verification (replaced by live modules in Stages 2-5)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any


def _build_weekly_sample() -> list[dict[str, Any]]:
    """Build 7 days of sample usage ending today."""
    today = date.today()
    template = [
        (276, 372),  # 4h 36m active, 6h 12m uptime
        (228, 324),  # 3h 48m
        (306, 420),  # 5h 06m
        (174, 246),  # 2h 54m
        (294, 408),  # 4h 54m
        (252, 330),  # 4h 12m
        (222, 318),  # Today: 3h 42m active, 5h 18m uptime
    ]
    rows: list[dict[str, Any]] = []
    for offset, (active_min, uptime_min) in enumerate(template):
        d = today - timedelta(days=6 - offset)
        is_today = offset == 6
        rows.append(
            {
                "date": d.isoformat(),
                "day": "Today" if is_today else d.strftime("%a"),
                "full_label": f"{d.strftime('%a, %b %d')}" + (" (Today)" if is_today else ""),
                "active_minutes": active_min,
                "uptime_minutes": uptime_min,
                "active_hours": round(active_min / 60, 1),
                "uptime_hours": round(uptime_min / 60, 1),
            }
        )
    return rows


def get_stage1_dashboard() -> dict[str, Any]:
    """Return deterministic sample telemetry, usage, storage, and cleaner preview data."""
    weekly = _build_weekly_sample()
    today_row = weekly[-1]
    today_active_min = today_row["active_minutes"]
    today_uptime_min = today_row["uptime_minutes"]

    return {
        "stage": "v1.0.0 · Sample Data",
        "device": {
            "model": "Windows PC",
            "cpu": "System Processor",
            "gpu": "GPU",
            "ram": "16 GB RAM",
            "os": "Windows 11",
        },
        "overview": {
            "cpu_pct": 24,
            "ram_pct": 52,
            "ram_used_gb": 8.3,
            "ram_total_gb": 16.0,
            "gpu_pct": 14,
            "gpu_vram_gb": 1.1,
            "gpu_vram_total_gb": 4.0,
            "disk_pct": 6,
            "net_down_mbps": 12.4,
            "net_up_mbps": 2.1,
            "net_adapter": "Wi-Fi",
            "cpu_temp": "Not available",
            "gpu_temp": "46 °C",
            "battery_pct": 84,
            "battery_state": "Plugged in · Charging",
            "battery_health": "91% (43.7 / 48.0 Wh)",
            "screen_time_today_min": today_active_min,
            "uptime_today_min": today_uptime_min,
            "primary_drive": {
                "letter": "C:",
                "free_gb": 286,
                "used_gb": 190,
                "total_gb": 476,
                "used_pct": 39.9,
            },
        },
        "performance": {
            "window_label": "Last 60 seconds",
            "cpu_history": [18, 22, 26, 21, 19, 25, 31, 28, 23, 20, 22, 24],
            "ram_history": [50, 50, 51, 51, 52, 52, 53, 52, 52, 51, 52, 52],
            "gpu_history": [8, 12, 18, 15, 10, 14, 22, 19, 13, 11, 15, 14],
            "disk_history": [4, 7, 12, 5, 3, 9, 14, 8, 4, 3, 5, 6],
            "cpu_freq_ghz": 3.85,
            "cpu_cores": "8C / 16T",
            "gpu_clock_mhz": 1125,
            "disk_read_mbps": 18.4,
            "disk_write_mbps": 6.2,
            "net_down_history": [2.0, 4.5, 12.4],
            "net_up_history": [0.4, 1.0, 2.1],
        },
        "usage": {
            "idle_threshold_min": 5,
            "weekly_history": weekly,
            "top_apps": [
                {"exe": "Code.exe", "name": "Visual Studio Code", "minutes": 96},
                {"exe": "chrome.exe", "name": "Google Chrome", "minutes": 68},
                {"exe": "WindowsTerminal.exe", "name": "Windows Terminal", "minutes": 31},
                {"exe": "explorer.exe", "name": "File Explorer", "minutes": 17},
                {"exe": "Spotify.exe", "name": "Spotify", "minutes": 10},
            ],
        },
        "storage": {
            "drives": [
                {
                    "letter": "C:",
                    "label": "Windows",
                    "fs": "NTFS",
                    "total_gb": 476.0,
                    "used_gb": 190.0,
                    "free_gb": 286.0,
                    "used_pct": 39.9,
                },
                {
                    "letter": "D:",
                    "label": "Games & Media",
                    "fs": "NTFS",
                    "total_gb": 953.0,
                    "used_gb": 412.0,
                    "free_gb": 541.0,
                    "used_pct": 43.2,
                },
            ]
        },
        "cleaner": {
            "mode": "Sample Preview (Scan activates in Stage 4)",
            "recycle_bin_count": 3,
            "recycle_bin_size_mb": 42.6,
            "items": [
                {
                    "id": "sample-1",
                    "category": "User Temp",
                    "path": r"C:\Users\User\AppData\Local\Temp\dx_shader_cache_01.tmp",
                    "size_bytes": 18_450_200,
                    "modified": "2026-12-03 18:14",
                    "older_than_24h": True,
                },
                {
                    "id": "sample-2",
                    "category": "Chrome Cache",
                    "path": r"C:\Users\User\AppData\Local\Google\Chrome\User Data\Default\Cache\Cache_Data\f_0004a2",
                    "size_bytes": 6_210_880,
                    "modified": "2026-12-04 09:40",
                    "older_than_24h": True,
                },
                {
                    "id": "sample-3",
                    "category": "Edge Cache",
                    "path": r"C:\Users\User\AppData\Local\Microsoft\Edge\User Data\Default\Code Cache\js\9c41b0",
                    "size_bytes": 2_140_000,
                    "modified": "2026-12-05 14:22",
                    "older_than_24h": False,
                },
                {
                    "id": "sample-4",
                    "category": "User Temp",
                    "path": r"C:\Users\User\AppData\Local\Temp\python_pip_wheel_build_cache_9921.tmp",
                    "size_bytes": 4_820_500,
                    "modified": "2026-12-05 15:05",
                    "older_than_24h": False,
                },
            ],
            "recycle_bin_items": [
                {
                    "name": "old_installer.exe",
                    "original_path": r"C:\Users\User\Downloads\old_installer.exe",
                    "size_bytes": 38_400_000,
                    "deleted_at": "2026-12-02 20:10",
                },
                {
                    "name": "notes_draft.txt",
                    "original_path": r"C:\Users\User\Desktop\notes_draft.txt",
                    "size_bytes": 12_400,
                    "deleted_at": "2026-12-04 11:05",
                },
                {
                    "name": "capture_01.png",
                    "original_path": r"C:\Users\User\Pictures\capture_01.png",
                    "size_bytes": 4_250_000,
                    "deleted_at": "2026-12-05 10:15",
                },
            ],
        },
    }
