"""Real clock and macOS host readings for the live reviewer commands.

Every reading fails closed: a command that cannot be run or read produces a
reading the existing guard refuses (unknown pressure, no mains, no memory). The
guard, not this module, decides whether a night may start or continue.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone

from .contracts import Priority, Reading
from .gates import EASTERN

GIB = 1024**3
PRESSURE_LEVELS = {1: "normal", 2: "warning", 4: "critical"}


class LiveClock:
    """Eastern wall clock with the monotonic and sleep calls the runner expects."""

    tz = EASTERN

    def now(self):
        return datetime.now(EASTERN)

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    def civil_today(self, hhmm):
        hour, minute = (int(part) for part in hhmm.split(":")[:2])
        return self.now().replace(hour=hour, minute=minute, second=0, microsecond=0)

    def next_civil(self, hhmm):
        """Next instant with local wall time hhmm, for Nightshift's admission readers."""
        candidate = self.civil_today(hhmm)
        if candidate <= self.now():
            candidate = datetime.combine(
                candidate.date() + timedelta(days=1), candidate.timetz().replace(tzinfo=None), tzinfo=EASTERN
            )
        return candidate


def _run(run, argv):
    result = run(argv, capture_output=True, text=True, timeout=2, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"{argv[0]} failed")
    return result.stdout


def _reclaimable_gib(vm_stat):
    size = re.search(r"page size of (\d+) bytes", vm_stat)
    if size is None:
        raise ValueError("unknown page size")
    pages = 0
    for label in ("free", "inactive"):
        match = re.search(rf"Pages {label}:\s+(\d+)\.", vm_stat)
        if match is None:
            raise ValueError(f"missing {label} pages")
        pages += int(match[1])
    return pages * int(size[1]) / GIB


def _swap_used_gib(swapusage):
    match = re.search(r"used = ([\d.]+)([MG])", swapusage)
    if match is None:
        raise ValueError("unknown swap usage")
    value = float(match[1])
    return value / 1024 if match[2] == "M" else value


def _owned_tree_gib(processes, root_pid):
    rows = {}
    for line in processes.splitlines():
        pid, parent, rss = (int(value) for value in line.split())
        rows[pid] = (parent, rss)
    if root_pid not in rows:
        raise ValueError("owned process is absent")
    owned = {root_pid}
    while True:
        children = {pid for pid, (parent, _) in rows.items() if parent in owned}
        if children <= owned:
            break
        owned.update(children)
    return sum(rows[pid][1] for pid in owned) / (1024 * 1024)


class MacHost:
    """Memory, power and sleep-hold readings from standard macOS commands.

    Free memory counts free and inactive pages. The awake budget is the time to
    the next 06:00 Eastern, and only while a system sleep hold
    (Nightshift's caffeinate) is visible. Without that hold the budget is zero.
    """

    def __init__(self, clock=None, run=subprocess.run, pid=None):
        self.clock = clock or LiveClock()
        self.run, self.pid = run, pid or os.getpid()

    def memory(self):
        at = self.clock.monotonic()
        try:
            free = _reclaimable_gib(_run(self.run, ["/usr/bin/vm_stat"]))
            swap = _swap_used_gib(_run(self.run, ["/usr/sbin/sysctl", "-n", "vm.swapusage"]))
            level = int(_run(self.run, ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]))
            pressure_at = self.clock.monotonic()
            mains = "AC Power" in _run(self.run, ["/usr/bin/pmset", "-g", "batt"]).splitlines()[0]
            held = re.search(
                r"PreventSystemSleep\s+1", _run(self.run, ["/usr/bin/pmset", "-g", "assertions"])
            )
            rss = int(_run(self.run, ["/bin/ps", "-o", "rss=", "-p", str(self.pid)])) * 1024 / GIB
            tool = _owned_tree_gib(_run(self.run, ["/bin/ps", "-axo", "pid=,ppid=,rss="]), self.pid)
        except Exception:
            return Reading(at, 0, 0, "unknown", False, 0, 0, 0)
        now = self.clock.now()
        dawn = now.replace(hour=6, minute=0, second=0, microsecond=0)
        if dawn <= now:
            dawn += timedelta(days=1)
        awake = (dawn.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds() if held else 0
        return Reading(
            at,
            free,
            swap,
            PRESSURE_LEVELS.get(level, "unknown"),
            mains,
            awake,
            rss,
            tool,
            cause="unknown",
            pressure_at=pressure_at,
        )

    def priority(self):
        # Captain activity comes from the idle monitor overlay and the Nightshift
        # tenant; this base reading claims no human signal of its own.
        return Priority(self.clock.monotonic())
