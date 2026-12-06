from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from playground.contracts import Approval, Limits, Request, Spec
from playground.fakes import FakeChecker, FakeClock, FakeGateway, FakeHost, FakeTools
from playground.records import Records
from playground.gates import EASTERN
from playground.nightshift import OWNERS, ScheduleState, Tenant, rung_binding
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
            host_factory(clock, memory, priority) if host_factory else FakeHost(clock, memory, priority),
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


class FakeAdmission:
    def __init__(self, *, aux=9, available=True):
        self.aux, self.available = aux, available
        self.ceiling = None

    def gather(self, job, deadline):
        return SimpleNamespace(
            aux_resident_gb=self.aux, resident_total_gb=self.aux, total_gb=48, headroom_gb=4
        )

    def evaluate(self, inputs):
        return SimpleNamespace(admitted=self.available)

    def validate(self, data, stem, ceiling):
        # Schema correctness is checked independently against actual Nightshift
        # in test_nightshift_contract, not asserted by this fake.
        self.ceiling = ceiling
        return data["job"]


@pytest.fixture
def tenant_rig(rig):
    def make(
        *,
        at=None,
        state_changes=(),
        rules=None,
        attempt_id="night-1",
        rung=1,
        peak_gib=2,
        review=None,
    ):
        start = at or datetime(2026, 11, 5, 22, tzinfo=EASTERN)
        clock = FakeClock(start)
        spec = Spec(
            attempt_id,
            "night",
            rung,
            "fixture",
            "approved",
            "fake",
            "hash",
            (("fake-model", "digest"),),
            start,
            start + timedelta(hours=8),
            Limits(elapsed_seconds=60, request_seconds=30),
        )
        if review is not None:
            spec = replace(spec, review=review)
        spec = replace(spec, approval=Approval("approved-rung", start, "captain", rung_binding(spec)))

        def schedule():
            state = ScheduleState(clock.monotonic(), OWNERS, known=True, dawn_ok=True, phase="NIGHT")
            for when, changes in state_changes:
                if clock.monotonic() >= when:
                    state = replace(state, **changes)
            return state

        tenant = Tenant(clock, FakeHost(clock), rules or FakeAdmission(), schedule, spec, peak_gib=peak_gib)
        gateway = FakeGateway(clock, spec.profile_hash, spec.models, ("stall",))

        def run():
            admitted, job = tenant.prepare(["/usr/bin/false"])
            services = Services(clock, tenant, gateway, FakeTools(clock), FakeChecker())
            result = run_attempt(admitted, [Request("synthetic")], services, rig.store)
            return result, job

        return tenant, clock, run

    return make
