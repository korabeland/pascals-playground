from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from playground.contracts import Approval, Limits, Spec
from playground.fakes import FakeChecker, FakeClock, FakeGateway, FakeHost, FakeTools
from playground.records import Records
from playground.runner import Services, run_attempt


@pytest.fixture
def rig(tmp_path):
    """One public runner boundary; all policy time and services are fake."""
    now = datetime(2026, 11, 4, 15, tzinfo=timezone.utc)
    store = Records(tmp_path / "private-records", Path(__file__).resolve().parents[1])

    def run(
        *,
        actions=(),
        mode="day",
        rung=1,
        limits=None,
        memory=(),
        priority=(),
        modes=("instant",),
        cancel_delay=0,
        tool_stall=False,
        tool_setup=True,
        checker_setup=True,
        checks=None,
        identity_changes=(),
        at=None,
        spec_changes=None,
        approval_changes=None,
        attempt_id="attempt-1",
        gateway_factory=None,
        host_factory=None,
        tools_factory=None,
    ):
        start = at or (now if mode == "day" else now.replace(hour=3) + timedelta(days=1))
        cap = limits or Limits(elapsed_seconds=1200 if mode == "day" else 7200)
        spec = Spec(
            attempt_id,
            mode,
            rung,
            "synthetic fixture",
            "approved synthetic brief",
            "fake-profile",
            "config-1",
            (("fake-local", "digest-1"),),
            start,
            start + timedelta(hours=3),
            cap,
            admission_reference="fake-admission" if mode == "night" else None,
        )
        if spec_changes:
            spec = replace(spec, **spec_changes)
        if mode == "day":
            a = Approval("approve-" + attempt_id, start, "captain", spec.binding())
            spec = replace(spec, approval=replace(a, **(approval_changes or {})))
        clock = FakeClock(start)
        services = Services(
            clock,
            host_factory(clock, memory, priority)
            if host_factory
            else FakeHost(clock, memory, priority),
            gateway_factory(clock, spec)
            if gateway_factory
            else FakeGateway(
                clock,
                spec.profile_hash,
                spec.models,
                modes,
                cancel_delay=cancel_delay,
                identity_changes=identity_changes,
            ),
            tools_factory(clock) if tools_factory else FakeTools(clock, stall=tool_stall, setup=tool_setup),
            FakeChecker(setup=checker_setup, checks=checks),
        )
        return run_attempt(spec, actions, services, store)

    run.store = store
    run.now = now
    return run
