"""Offline service fixtures. These adapters never discover or contact a model."""

from __future__ import annotations

import os
import signal
from dataclasses import replace
from datetime import datetime, timedelta

from .contracts import Priority, Reading, Reply, utc_instant


class FakeClock:
    def __init__(self, now: datetime):
        utc_instant(now)
        self.origin = now
        self.seconds = 0.0

    def now(self):
        return (utc_instant(self.origin) + timedelta(seconds=self.seconds)).astimezone(
            self.origin.tzinfo
        )

    def monotonic(self):
        return self.seconds

    def sleep(self, seconds):
        self.seconds += seconds


class FakeHost:
    def __init__(self, clock, memory_changes=(), priority_changes=()):
        self.clock = clock
        self.memory_changes = memory_changes
        self.priority_changes = priority_changes

    def memory(self):
        reading = Reading(self.clock.monotonic(), 20)
        for at, changes in self.memory_changes:
            if self.clock.monotonic() >= at:
                reading = replace(reading, **changes)
        return reading

    def priority(self):
        priority = Priority(self.clock.monotonic())
        for at, changes in self.priority_changes:
            if self.clock.monotonic() >= at:
                priority = replace(priority, **changes)
                if changes.get("captain_active") and "captain_at" not in changes:
                    priority = replace(priority, captain_at=at)
        return priority


class FakeGateway:
    transport = "fake"

    def __init__(
        self, clock, profile_hash, models, modes=("instant",), *, cancel_delay=0, identity_changes=()
    ):
        self.clock, self.profile_hash, self.models = clock, profile_hash, models
        self.modes = modes
        self.cancel_delay = cancel_delay
        self.identity_changes = identity_changes
        self.calls = []
        self.cancelled = []
        self.started_cancel = {}
        self.active = None

    def identity(self):
        identity = self.profile_hash, self.models
        for at, value in self.identity_changes:
            if self.clock.monotonic() >= at:
                identity = value
        return identity

    def begin(self, request_id, prompt, cap, deadline):
        self.calls.append(request_id)
        self.active = request_id
        self.cap = cap

    def poll(self, request_id):
        mode = self.modes[min(len(self.calls) - 1, len(self.modes) - 1)]
        if mode == "crash":
            os._exit(37)
        if mode == "kill":
            os.kill(os.getpid(), signal.SIGKILL)
        if mode == "stall":
            return None
        if mode == "slow":
            self.clock.sleep(2)
        if mode == "duplicate":
            return Reply(self.calls[0], "duplicate delivery", 3)
        if mode == "oversized":
            return Reply(request_id, "too much", self.cap + 1)
        return Reply(request_id, "fake answer", min(3, self.cap), cut_off=mode == "cutoff")

    def cancel(self, request_id):
        self.started_cancel.setdefault(request_id, self.clock.monotonic())
        if self.clock.monotonic() - self.started_cancel[request_id] < self.cancel_delay:
            return False
        self.cancelled.append(request_id)
        if self.active == request_id:
            self.active = None
        return True


class FakeTools:
    def __init__(self, clock, *, stall=False, setup=True, cancel_delay=0):
        self.clock, self.stall, self.available = clock, stall, setup
        self.cancel_delay = cancel_delay
        self.started_cancel = None
        self.files = {}
        self.result = None

    def setup(self):
        return self.available

    def begin(self, tool):
        if tool.operation == "write":
            self.files[tool.path] = tool.content
        self.result = {"content": self.files.get(tool.path, "")}

    def poll(self):
        return None if self.stall else self.result

    def cancel(self):
        if self.started_cancel is None:
            self.started_cancel = self.clock.monotonic()
        return self.clock.monotonic() - self.started_cancel >= self.cancel_delay


class FakeChecker:
    version = "p1-fake-code-check-v1"

    def __init__(self, *, setup=True, checks=None):
        self.available = setup
        self.checks = {"fake_service_contract": True} if checks is None else checks

    def setup(self):
        return self.available

    def check(self):
        return self.checks
