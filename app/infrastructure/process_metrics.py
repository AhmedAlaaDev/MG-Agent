"""Process and container resource readings for the observability dashboard.

Readings come from Linux /proc and cgroup v2 files, as in the production container. Where a file does not
exist (Windows, macOS, cgroup v1) the reading is None.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Optional

_STARTED_AT = time.time()
_cpu_lock = threading.Lock()
_last_cpu_sample: Optional[tuple[float, int]] = None


def _read(path: str) -> Optional[str]:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _memory_rss_mb() -> Optional[float]:
    status = _read("/proc/self/status") or ""
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024, 1)
    return None


def _cgroup_mb(path: str) -> Optional[float]:
    value = _read(path)
    if value is None or not value.isdigit():
        return None
    return round(int(value) / (1024 * 1024), 1)


def _cgroup_cpu_limit() -> Optional[float]:
    value = _read("/sys/fs/cgroup/cpu.max")
    if not value:
        return None
    quota, period = value.split()[:2]
    return None if quota == "max" else round(int(quota) / int(period), 2)


def _cgroup_cpu_usage_usec() -> Optional[int]:
    for line in (_read("/sys/fs/cgroup/cpu.stat") or "").splitlines():
        name, _, value = line.partition(" ")
        if name == "usage_usec":
            return int(value)
    return None


def _cpus_in_use() -> Optional[float]:
    """CPUs the container used since the previous reading (1.0 = one full CPU)."""
    global _last_cpu_sample
    usage = _cgroup_cpu_usage_usec()
    if usage is None:
        return None
    now = time.monotonic()
    with _cpu_lock:
        previous, _last_cpu_sample = _last_cpu_sample, (now, usage)
    if previous is None or now <= previous[0]:
        return None
    return round((usage - previous[1]) / 1_000_000 / (now - previous[0]), 2)


def process_snapshot() -> dict:
    load = os.getloadavg() if hasattr(os, "getloadavg") else None
    return {
        "pid": os.getpid(),
        "startedAt": _STARTED_AT,
        "uptimeSeconds": round(time.time() - _STARTED_AT),
        "threads": threading.active_count(),
        "memoryRssMb": _memory_rss_mb(),
        "containerMemoryMb": _cgroup_mb("/sys/fs/cgroup/memory.current"),
        "containerMemoryLimitMb": _cgroup_mb("/sys/fs/cgroup/memory.max"),
        "cpuLimit": _cgroup_cpu_limit(),
        "cpusInUse": _cpus_in_use(),
        "loadAverage1m": round(load[0], 2) if load else None,
    }
