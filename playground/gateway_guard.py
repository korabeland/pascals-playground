"""Own one gateway process tree for one pilot arm. Standard library only.

Run as `python -I gateway_guard.py --lease S --grace S --log FILE --remove DIR -- COMMAND...`
in its own session, so a Nightshift group kill of the arm cannot reach it. The
guard starts COMMAND in a second session of its own, then reaps the whole tree
when any of these happens: the arm exits or is killed (the guard's parent
changes), the arm writes a line or closes standard input, COMMAND exits, or the
lease expires. It exits only after the tree is gone, and reports what it saw as
one JSON line per event on standard output. DIR (a `pg-*` folder) is deleted last when the arm is gone.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time


def table():
    """{pid: parent pid} for every process, from ps."""
    out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    rows = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and all(field.isdigit() for field in fields):
            rows[int(fields[0])] = int(fields[1])
    return rows


def descendants(root):
    rows = table()
    found, frontier = set(), {root}
    while frontier:
        frontier = {pid for pid, parent in rows.items() if parent in frontier and pid not in found}
        found |= frontier
    return found


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def send(pid, number, group=False):
    try:
        (os.killpg if group else os.kill)(pid, number)
    except (ProcessLookupError, PermissionError):
        pass


def reap(child, seen, grace):
    """Stop the child's group, then any member that left it. Returns the pids still alive."""
    seen = set(seen) | {child.pid} | descendants(child.pid)
    for number, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        send(child.pid, number, group=True)
        for pid in seen - {child.pid}:
            send(pid, number)  # a descendant that left the group is still ours
        until = time.monotonic() + wait
        while time.monotonic() < until:
            child.poll()
            if child.returncode is not None and not any(alive(pid) for pid in seen - {child.pid}):
                return []
            time.sleep(0.05)
    return sorted(pid for pid in seen if alive(pid) and pid != child.pid)


def emit(**event):
    try:
        print(json.dumps(event), flush=True)
    except (BrokenPipeError, ValueError, OSError):
        pass  # the arm is gone; cleanup does not depend on telling it


def main(argv):
    split = argv.index("--")
    options, command = argv[:split], argv[split + 1 :]
    settings = dict(zip(options[::2], options[1::2]))
    lease, grace, log = float(settings["--lease"]), float(settings["--grace"]), settings["--log"]
    parent = os.getppid()
    stopping = []
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, lambda *_: stopping.append(number))
    with open(log, "ab") as output:
        child = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        )
    emit(event="started", pid=child.pid, guard=os.getpid())
    deadline, reason, seen, next_scan = time.monotonic() + lease, None, set(), 0.0
    while reason is None:
        ready, _, _ = select.select([0], [], [], 0.2)
        if ready and not os.read(0, 4096):
            reason = "arm_closed"
        elif ready:
            reason = "stop_requested"
        elif os.getppid() != parent:
            reason = "arm_exited"
        elif stopping:
            reason = "signal"
        elif child.poll() is not None:
            reason = "gateway_exited"
        elif time.monotonic() >= deadline:
            reason = "lease_expired"
        elif time.monotonic() >= next_scan:
            seen, next_scan = descendants(child.pid), time.monotonic() + 1.0
    leftover = reap(child, seen, grace)
    abandoned = reason not in ("stop_requested", "gateway_exited")  # else the arm still reads the log
    if abandoned and not leftover and os.path.basename(settings["--remove"]).startswith("pg-"):
        shutil.rmtree(settings["--remove"], ignore_errors=True)
    emit(event="done", reason=reason, exit=child.returncode, leftover=leftover)
    return 1 if leftover else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
