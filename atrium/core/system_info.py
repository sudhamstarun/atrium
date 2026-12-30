"""Lightweight macOS/POSIX host telemetry (memory, disk, uptime) without extra deps."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from typing import Any


def _macos_memory_summary() -> dict[str, Any] | None:
    if platform.system() != "Darwin":
        return None
    try:
        total_raw = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"], text=True, timeout=2
        ).strip()
        total_bytes = int(total_raw)
        vm_out = subprocess.check_output(["vm_stat"], text=True, timeout=2)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    page_size = 16384
    stats: dict[str, int] = {}
    for line in vm_out.splitlines():
        if "page size of" in line:
            parts = line.split("page size of", 1)[1].strip().split()
            if parts and parts[0].isdigit():
                page_size = int(parts[0])
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        cleaned = val.strip().rstrip(".")
        if cleaned.isdigit():
            stats[key.strip()] = int(cleaned)

    free_pages = (
        stats.get("Pages free", 0)
        + stats.get("Pages inactive", 0)
        + stats.get("Pages speculative", 0)
    )
    wired_pages = stats.get("Pages wired down", 0)
    active_pages = stats.get("Pages active", 0)
    compressed_pages = stats.get("Pages occupied by compressor", 0)

    gib = 1024**3
    return {
        "total_gb": round(total_bytes / gib, 2),
        "available_est_gb": round((free_pages * page_size) / gib, 2),
        "active_gb": round((active_pages * page_size) / gib, 2),
        "wired_gb": round((wired_pages * page_size) / gib, 2),
        "compressed_gb": round((compressed_pages * page_size) / gib, 2),
    }


def get_disk_summary(path: str = "/") -> dict[str, Any]:
    usage = shutil.disk_usage(path)
    gib = 1024**3
    return {
        "path": path,
        "total_gb": round(usage.total / gib, 2),
        "used_gb": round(usage.used / gib, 2),
        "free_gb": round(usage.free / gib, 2),
        "used_percent": round((usage.used / usage.total) * 100, 1) if usage.total else 0.0,
    }


def get_host_summary(started_at_monotonic: float | None = None) -> dict[str, Any]:
    uptime = round(time.monotonic() - started_at_monotonic, 2) if started_at_monotonic else None
    return {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "cpu_count": os.cpu_count(),
        "server_uptime_seconds": uptime,
        "memory": _macos_memory_summary(),
        "disk": get_disk_summary("/"),
    }
