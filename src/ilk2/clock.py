"""Clocks. Bounds use monotonic time, which does not advance while the Mac sleeps (docs/02 §2.10).

time.monotonic() on macOS is mach_absolute_time based and shared by every process on one boot,
so a value written by one process can be compared with another's on the same boot. The boot
time is stored next to it; values from a different boot are not comparable.

On Linux (fleet c, WSL2; Chad, Dec 8) time.monotonic() is CLOCK_MONOTONIC: also one clock per
boot, shared by every process, and also stopped during suspend. The boot identity there is the
kernel's boot_id, not /proc/stat `btime`: btime is derived from the wall clock, and WSL steps
the wall clock (it moved 4 s within 30 min on fleet c), so a btime compare reads as a reboot.
"""

from __future__ import annotations

import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def wall() -> float:
    return time.time()


def mono() -> float:
    return time.monotonic()


@lru_cache(maxsize=1)
def boot_time() -> int:
    """A per-boot value that changes only on reboot; only ever compared for equality.
    macOS: kern.boottime in epoch seconds. Linux: the boot_id, as an integer."""
    if sys.platform.startswith("linux"):
        return linux_boot_id(BOOT_ID.read_text())
    out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True,
                         check=True).stdout
    # "{ sec = 1760000000, usec = 123 } Mon Oct 13 ..."
    return int(out.split("sec =")[1].split(",")[0])


def linux_boot_id(text: str) -> int:
    """The kernel's random boot_id (a UUID, new on every boot) as a 63-bit integer, so it fits
    the INTEGER boot_time columns. A malformed id raises: no guessed boot."""
    hexid = text.strip().replace("-", "")
    if len(hexid) != 32:
        raise RuntimeError(f"malformed boot_id {text.strip()!r}")
    return int(hexid, 16) >> 65
