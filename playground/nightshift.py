"""Build-only Nightshift tenant contract. No submit, queue writer or launcher."""

from __future__ import annotations

import math
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace

from .contracts import utc_instant
from .gates import EASTERN, Stop, night_key


@dataclass(frozen=True)
class ProtectedJob:
    owner: str
    name: str
    active: bool = False
    starts_in_seconds: float | None = None


@dataclass(frozen=True)
class ScheduleState:
    """Complete occupancy observation, not a claim inferred from a timer name.

    The collector must cover Hermes cron, Perian spine, launchd, and Nightshift.
    Unknown occupancy or a missing owner refuses work. No collector is installed
    by P4; tests supply explicit synthetic observations.
    """

    at: float
    owners: frozenset[str]
    known: bool = False
    captain_pending: bool = False
    captain_active: bool = False
    protected_active: bool = False
    protected_in_seconds: float | None = None
    dawn_ok: bool = False
    phase: str = "UNKNOWN"
    jobs: tuple[ProtectedJob, ...] = ()


OWNERS = frozenset({"hermes", "perian", "launchd", "nightshift"})


def rung_binding(spec):
    """Approve fixed work inputs once, independently of each night's window."""
    anchor = datetime(2000, 1, 1, tzinfo=timezone.utc)
    return replace(spec, window_start=anchor, window_end=anchor + timedelta(hours=8)).binding()


def job_toml(data):
    """Render the validated inline job without writing any queue or file."""
    return "[job]\n" + "".join(
        f"{key} = {json.dumps(value, ensure_ascii=False, allow_nan=False)}\n"
        for key, value in data["job"].items()
    )


class NightshiftRules:
    """Explicit read-only access to Nightshift's actual validator and admission.

    Caller supplies configuration, clock and an Ollama-compatible client. In P4
    the client must be fake. Constructing this object does not read live state;
    gather() does use Nightshift's configured readers. There is no submit API.
    """

    def __init__(self, config, clock, client):
        self.config, self.clock, self.client = config, clock, client
        self.inbox = import_module("nightshift.lib.inbox")
        self.admission = import_module("nightshift.lib.admission")

    def validate(self, data, stem, ceiling):
        return self.inbox.validate_submission(data, stem, nominal_night_min=480, ceiling_gb=ceiling)

    def gather(self, job, deadline):
        return self.admission.gather_admission_inputs(
            self.config, self.clock, self.client, SimpleNamespace(**job), vacate_deadline=deadline
        )

    def evaluate(self, inputs):
        return self.admission.evaluate_admission(inputs)


class Tenant:
    """Rechecked at preparation, runner admission, and every running poll.

    schedule() and rules are injected service boundaries. A successful prepare
    returns data only. It neither reserves a queue position nor authorizes live
    submission. Nightshift still needs atomic subordinate-priority support before
    this tenant can go live.
    """

    def __init__(self, clock, host, rules, schedule, spec, *, peak_gib):
        spec.validate()
        if spec.mode != "night":
            raise ValueError("Nightshift accepts night attempts only")
        if not math.isfinite(peak_gib) or not 1 <= peak_gib <= 2 or spec.limits.tool_gib > peak_gib:
            raise ValueError("P4 build trials declare 1-2 GiB")
        approval = spec.approval
        if (
            not approval
            or approval.actor != "captain"
            or not approval.reference
            or approval.binding != rung_binding(spec)
        ):
            raise ValueError("captain-approved rung inputs required")
        utc_instant(approval.approved_at)
        if utc_instant(approval.approved_at) > utc_instant(clock.now()):
            raise ValueError("approval is in the future")
        self.clock, self.host, self.rules, self.schedule = clock, host, rules, schedule
        self.spec, self.peak_gib = spec, peak_gib
        local = clock.now().astimezone(EASTERN)
        self.night = night_key(local)
        self.deadline = local.replace(hour=6, minute=0, second=0, microsecond=0)
        if local.hour >= 22:
            self.deadline += timedelta(days=1)
        self.closed = None

    def _check(self):
        if self.closed:
            raise Stop(self.closed, "operational_abort")
        try:
            now = self.clock.now()
            local = now.astimezone(EASTERN)
            if not (local.hour >= 22 or local.hour < 6) or night_key(local) != self.night:
                raise Stop("night_window", "operational_abort")
            if (
                not utc_instant(self.spec.window_start)
                <= utc_instant(now)
                < utc_instant(self.spec.window_end)
            ):
                raise Stop("window_closed", "operational_abort")
            state = self.schedule()
            age = self.clock.monotonic() - state.at
            if (
                not math.isfinite(age)
                or not 0 <= age <= 5
                or state.known is not True
                or state.owners != OWNERS
            ):
                raise Stop("schedule_unknown", "setup_failure")
            if state.phase != "NIGHT" or state.dawn_ok is not True:
                raise Stop("handback_unproven", "operational_abort")
            if state.captain_active or state.captain_pending:
                raise Stop("captain_priority", "operational_abort")
            for job in state.jobs:
                if job.owner not in OWNERS or not job.name:
                    raise Stop("schedule_unknown", "setup_failure")
                countdown = job.starts_in_seconds
                if countdown is not None and not math.isfinite(countdown):
                    raise Stop("schedule_unknown", "setup_failure")
                if job.active or (countdown is not None and countdown - age <= 10):
                    raise Stop("protected_job", "operational_abort")
            remaining = state.protected_in_seconds
            if remaining is not None and not math.isfinite(remaining):
                raise Stop("schedule_unknown", "setup_failure")
            if state.protected_active or (remaining is not None and remaining - age <= 10):
                raise Stop("protected_job", "operational_abort")
            job = {"peak_gb": self.peak_gib, "duration_cap_min": self.spec.limits.elapsed_seconds / 60}
            inputs = self.rules.gather(job, self.deadline)
            values = (inputs.aux_resident_gb, inputs.resident_total_gb, inputs.total_gb, inputs.headroom_gb)
            if any(not math.isfinite(v) or v < 0 for v in values):
                raise Stop("admission_unknown", "setup_failure")
            # Retain the approved aux floor even when Nightshift releases its own
            # reservation after verified absence. Also evaluate actual live fit.
            ceiling = min(inputs.total_gb - inputs.headroom_gb, 48 - 4) - max(9, inputs.aux_resident_gb)
            if self.peak_gib > ceiling or not self.rules.evaluate(inputs).admitted:
                raise Stop("night_admission_lost", "operational_abort")
            return ceiling
        except Stop as exc:
            self.closed = exc.reason
            raise
        except Exception as exc:
            self.closed = "admission_unknown"
            raise Stop(self.closed, "setup_failure") from exc

    def prepare(self, command):
        ceiling = self._check()
        job = {
            "project": "pascals-playground",
            "id": self.spec.attempt_id,
            "command": list(command),
            "duration_cap_min": self.spec.limits.elapsed_seconds / 60,
            "estimate_min": self.spec.limits.elapsed_seconds / 60,
            "peak_gb": self.peak_gib,
            "models": [tag for tag, _ in self.spec.models],
            "on_preempt": "kill-safe",
            "grace_s": 2,
        }
        validated = self.rules.validate({"job": job}, self.spec.attempt_id, ceiling)
        reference = f"nightshift-build-only:{self.night}:{self.spec.binding()}"
        return replace(self.spec, admission_reference=reference), {"job": validated}

    def memory(self):
        return self.host.memory()

    def priority(self):
        base = self.host.priority()
        try:
            self._check()
        except Stop:
            return replace(base, night_admitted=False)
        return base
