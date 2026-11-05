"""Sticky human priority shared with the P1 worker across fork.

The gateway calls before_human_turn BEFORE dispatch, without passing the human
message to Playground. No cancellation or model operation runs on that path.
The worker's existing Guard consumes priority() and closes its own Lease.
"""

from __future__ import annotations

import ctypes
import math
import multiprocessing
import threading
import time
from dataclasses import replace


class Activity:
    def __init__(self):
        ctx = multiprocessing.get_context("fork")
        self.lock = ctx.RLock()
        self.closed = ctx.RawValue("b", False)
        self.known = ctx.RawValue("b", False)
        self.sample_at = ctx.RawValue("d", 0)
        self.signal_at = ctx.RawValue("d", -1)

    def idle_sample(self, seconds, *, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if not math.isfinite(seconds) or seconds < 0 or not math.isfinite(now):
                self.closed.value = True
                self.known.value = False
                return
            self.known.value, self.sample_at.value = True, now
            if seconds <= 2:
                self._close(now - seconds)

    def _close(self, at):
        if not self.closed.value:
            self.signal_at.value = at
        self.closed.value = True

    def human_signal(self, *, now=None):
        with self.lock:
            self._close(time.monotonic() if now is None else now)

    def unavailable(self):
        with self.lock:
            self.closed.value, self.known.value = True, False

    def before_human_turn(self, dispatch, *args, **kwargs):
        """Always dispatch the caller's original work, even if signalling fails."""
        try:
            self.human_signal()
        except Exception:
            self.unavailable()
        return dispatch(*args, **kwargs)

    def state(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            known = bool(self.known.value and 0 <= now - self.sample_at.value <= 0.5)
            return known, bool(self.closed.value), self.signal_at.value

    def admit(self, start):
        # Start must only enqueue work. Never hold this lock for network I/O.
        with self.lock:
            known, closed, _ = self.state()
            if not known or closed:
                raise RuntimeError(
                    "captain activity or unknown signal closes Playground"
                )
            return start()


class PriorityHost:
    """Overlay human signals without weakening P1's existing host readings."""

    def __init__(self, host, activity, monotonic=time.monotonic):
        self.host, self.activity, self.monotonic = host, activity, monotonic

    def memory(self):
        return self.host.memory()

    def priority(self):
        original = self.host.priority()
        known, active, at = self.activity.state(self.monotonic())
        signal_at = at if active and at >= 0 else None
        if original.captain_active:
            signal_at = (
                min(signal_at, original.captain_at)
                if signal_at is not None and original.captain_at is not None
                else original.captain_at
            )
        return replace(
            original,
            known=original.known and known,
            captain_active=original.captain_active or active,
            captain_at=signal_at,
        )


class MacIdle:
    """Public CoreGraphics last-user-input reading via Python's standard library."""

    def __init__(self):
        library = ctypes.CDLL(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        self.read = library.CGEventSourceSecondsSinceLastEventType
        self.read.argtypes = (ctypes.c_int, ctypes.c_uint32)
        self.read.restype = ctypes.c_double

    def __call__(self):
        # Combined session state; kCGAnyInputEventType. No event content is read.
        return self.read(0, 0xFFFFFFFF)


class Monitor:
    def __init__(self, activity, read_idle=None):
        self.activity = activity
        self.read_idle = read_idle
        self.stop = threading.Event()
        self.thread = None

    def sample(self):
        try:
            if self.read_idle is None:
                self.read_idle = MacIdle()
            self.activity.idle_sample(self.read_idle())
        except Exception:
            self.activity.unavailable()

    def start(self):
        if self.thread is not None:
            raise RuntimeError("monitor already started")
        self.sample()

        def watch():
            while not self.stop.wait(0.1):
                self.sample()

        self.thread = threading.Thread(target=watch, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=0.5)
        self.activity.unavailable()
