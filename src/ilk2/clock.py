"""Clocks. Bounds use monotonic time, which does not advance while the Mac sleeps (docs/02 §2.10).

time.monotonic() on macOS is mach_absolute_time based and shared by every process on one boot,
so a value written by one process can be compared with another's on the same boot. The boot
time is stored next to it; values from a different boot are not comparable.

On Linux (fleet c, WSL2; Chad, Dec 8) time.monotonic() is CLOCK_MONOTONIC: also one clock per
boot, shared by every process, and also stopped during suspend. The boot time comes from the
`btime` line of /proc/stat instead of sysctl.
"""

from __future__ import annotations

import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

PROC_STAT = Path("/proc/stat")


def wall() -> float:
    return time.time()


def mono() -> float:
    return time.monotonic()


@lru_cache(maxsize=1)
def boot_time() -> int:
    """Boot time in epoch seconds; changes only on reboot. macOS: kern.boottime. Linux: btime."""
    if sys.platform.startswith("linux"):
        return linux_btime(PROC_STAT.read_text())
    out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True,
                         check=True).stdout
    # "{ sec = 1760000000, usec = 123 } Mon Oct 13 ..."
    return int(out.split("sec =")[1].split(",")[0])


def linux_btime(proc_stat: str) -> int:
    """The `btime <seconds>` line of /proc/stat. A missing line raises: no guessed boot time."""
    for line in proc_stat.splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    raise RuntimeError("/proc/stat has no btime line")
