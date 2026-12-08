"""Build-only Nightshift tenant contract. No submit, queue writer or launcher."""

from __future__ import annotations

import math
import json
import os
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace
from pathlib import Path
from time import monotonic as _monotonic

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
    dawn_ok: bool = False
    phase: str = "UNKNOWN"
    jobs: tuple[ProtectedJob, ...] = ()


OWNERS = frozenset({"hermes", "perian", "launchd", "nightshift"})
SCHEDULE_FIELDS = frozenset(
    {"at", "owners", "known", "captain_pending", "captain_active", "dawn_ok", "phase", "jobs"}
)
JOB_FIELDS = frozenset({"owner", "name", "active", "starts_in_seconds"})
# Nightshift's foreman sets this variable in the environment of every job it launches
# (nightshift/foreman.py, job_environment). Its presence marks a Nightshift job process.
NIGHTSHIFT_JOB_ENV = "NIGHTSHIFT_PYTHON"


def _unknown_schedule(at):
    return ScheduleState(at=at, owners=frozenset(), known=False)


def _parse_schedule(payload):
    if not isinstance(payload, dict) or set(payload) != SCHEDULE_FIELDS:
        raise ValueError("unexpected occupancy fields")
    at = payload["at"]
    owners = payload["owners"]
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise ValueError("invalid observation time")
    if not isinstance(owners, list) or any(not isinstance(owner, str) for owner in owners):
        raise ValueError("invalid covered owners")
    if len(owners) != len(set(owners)):
        raise ValueError("duplicate covered owner")
    for field in ("known", "captain_pending", "captain_active", "dawn_ok"):
        if type(payload[field]) is not bool:
            raise ValueError(f"invalid {field}")
    if not isinstance(payload["phase"], str):
        raise ValueError("invalid phase")
    if not isinstance(payload["jobs"], list):
        raise ValueError("invalid jobs")
    jobs = []
    for entry in payload["jobs"]:
        if not isinstance(entry, dict) or set(entry) != JOB_FIELDS:
            raise ValueError("unexpected protected job fields")
        owner, name, active, countdown = (
            entry[key] for key in ("owner", "name", "active", "starts_in_seconds")
        )
        if not isinstance(owner, str) or not isinstance(name, str) or type(active) is not bool:
            raise ValueError("invalid protected job")
        if countdown is not None and (
            isinstance(countdown, bool)
            or not isinstance(countdown, (int, float))
            or not math.isfinite(countdown)
        ):
            raise ValueError("invalid protected job countdown")
        jobs.append(ProtectedJob(owner, name, active, countdown))
    return ScheduleState(
        at=float(at),
        owners=frozenset(owners),
        known=payload["known"],
        captain_pending=payload["captain_pending"],
        captain_active=payload["captain_active"],
        dawn_ok=payload["dawn_ok"],
        phase=payload["phase"],
        jobs=tuple(jobs),
    )


def read_schedule(checkout=None, *, runner=subprocess.run, monotonic=_monotonic):
    """Read one validated occupancy snapshot from an explicit Nightshift checkout."""
    now = monotonic()
    configured = checkout if checkout is not None else os.environ.get("PLAYGROUND_NIGHTSHIFT_CHECKOUT")
    if not configured:
        return _unknown_schedule(now)
    try:
        root = Path(configured).resolve(strict=True)
        if not root.is_dir():
            return _unknown_schedule(now)
        result = runner(
            ["python3", "-m", "nightshift.occupancy"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if result.returncode != 0:
            return _unknown_schedule(now)
        state = _parse_schedule(json.loads(result.stdout))
        if state.owners != OWNERS:
            return _unknown_schedule(now)
        return state
    except Exception:
        return _unknown_schedule(now)


def rung_binding(spec):
    """Approve fixed work inputs once, independently of retry feedback and window."""
    anchor = datetime(2000, 1, 1, tzinfo=timezone.utc)
    return replace(
        spec,
        window_start=anchor,
        window_end=anchor + timedelta(hours=8),
        previous_errors=(),
    ).binding()


def job_toml(data):
    """Render the validated inline job without writing any queue or file."""
    return "[job]\n" + "".join(
        f"{key} = {json.dumps(value, ensure_ascii=False, allow_nan=False)}\n"
        for key, value in data["job"].items()
    )


class NightshiftRules:
    """Explicit read-only access to Nightshift's actual validator and admission.

    Caller supplies configuration, clock and an Ollama-compatible client.
    Constructing this object does not read live state; gather() uses Nightshift's
    configured readers.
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
    returns data only. Live submission is explicit and goes through Nightshift's
    own submit command.
    """

    def __init__(self, clock, host, rules, schedule=None, spec=None, *, peak_gib):
        if spec is None:
            raise ValueError("Nightshift specification required")
        spec.validate()
        if spec.mode != "night":
            raise ValueError("Nightshift accepts night attempts only")
        if not math.isfinite(peak_gib) or not 1 <= peak_gib <= 30 or spec.limits.tool_gib > peak_gib:
            raise ValueError("Playground jobs declare 1-30 GiB")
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
        self.clock, self.host, self.rules = clock, host, rules
        self.schedule = schedule if schedule is not None else lambda: read_schedule(monotonic=clock.monotonic)
        self.spec, self.peak_gib = spec, peak_gib
        self.admitted_binding = None
        local = clock.now().astimezone(EASTERN)
        self.night = night_key(local)
        self.deadline = local.replace(hour=6, minute=0, second=0, microsecond=0)
        if local.hour >= 22:
            self.deadline += timedelta(days=1)
        self.closed = None
        self._closed_blocking = None

    def _check(self):
        if self.closed:
            raise Stop(self.closed, "operational_abort", blocking=self._closed_blocking)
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
            pilot = self._is_pilot()
            under_nightshift_job = bool(os.environ.get(NIGHTSHIFT_JOB_ENV))
            blocking = []
            for job in state.jobs:
                if job.owner not in OWNERS or not job.name:
                    raise Stop("schedule_unknown", "setup_failure")
                countdown = job.starts_in_seconds
                if countdown is not None and not math.isfinite(countdown):
                    raise Stop("schedule_unknown", "setup_failure")
                adjusted_countdown = countdown - age if countdown is not None else None
                always_on = job.owner == "launchd" and countdown is None
                nightshift_supervisor = (
                    job.owner == "nightshift" and job.name == "supervisor" and countdown is None
                )
                idle_launchd_without_visible_start = (
                    job.owner == "launchd" and not job.active and countdown == 0
                )
                idle_nightshift_timer = (
                    job.owner == "nightshift"
                    and job.name in {"foreman-tick", "watchdog"}
                    and not job.active
                    and countdown == 0
                )
                imminent_perian_pilot_job = (
                    pilot
                    and job.owner == "perian"
                    and job.name in {"aux-watchdog", "stall-alert"}
                    and not job.active
                    and adjusted_countdown is not None
                    and adjusted_countdown >= 0
                )
                # The pilot arm runs under the foreman-tick that launched it, so that tick
                # is always active with no countdown. Exempt it only for a pilot arm that
                # is itself a Nightshift job; any other active tick still blocks.
                pilot_arm_under_foreman_tick = (
                    pilot
                    and under_nightshift_job
                    and job.owner == "nightshift"
                    and job.name == "foreman-tick"
                    and job.active
                    and countdown is None
                )
                exempt_background_job = (
                    always_on
                    or nightshift_supervisor
                    or idle_launchd_without_visible_start
                    or idle_nightshift_timer
                    or pilot_arm_under_foreman_tick
                )
                if (job.active and not exempt_background_job) or (
                    adjusted_countdown is not None
                    and not exempt_background_job
                    and not imminent_perian_pilot_job
                    and adjusted_countdown <= 10
                ):
                    blocking.append(
                        {
                            "owner": job.owner,
                            "label": job.name,
                            "active": job.active,
                            "starts_in_seconds": job.starts_in_seconds,
                        }
                    )
            if blocking:
                raise Stop("protected_job", "operational_abort", blocking=blocking)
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
            self._closed_blocking = exc.blocking
            raise
        except Exception as exc:
            self.closed = "admission_unknown"
            raise Stop(self.closed, "setup_failure") from exc

    def prepare(self, command):
        ceiling = self._check()
        review = self.spec.review
        calibration = review is not None and review.arm == "calibration"
        if calibration and len(review.reviewer_models) != 1:
            raise ValueError("each reviewer calibration job must declare exactly one reviewer model")
        pilot = self._is_pilot()
        if calibration:
            models = [tag for tag, _ in review.reviewer_models]
        else:
            # A pilot full arm uses the builder and its reviewer, one at a time;
            # the declared peak covers the larger of the two.
            models = [tag for tag, _ in self.spec.models]
            if pilot and review.arm == "full":
                models += [tag for tag, _ in review.reviewer_models]
        job = {
            "project": "pascals-playground",
            "id": self.spec.attempt_id,
            "command": list(command),
            "duration_cap_min": self.spec.limits.elapsed_seconds / 60,
            "estimate_min": self.spec.limits.elapsed_seconds / 60,
            "peak_gb": self.peak_gib,
            "models": models,
            "priority": "playground",
            "on_preempt": "kill-safe",
            "grace_s": 2,
        }
        validated = self.rules.validate({"job": job}, self.spec.attempt_id, ceiling)
        route = "reviewer-calibration" if calibration else "diagnostician-pilot" if pilot else "build-only"
        reference = f"nightshift-{route}:{self.night}:{self.spec.binding()}"
        admitted = replace(self.spec, admission_reference=reference)
        self.admitted_binding = admitted.binding()
        return admitted, {"job": validated}

    def _is_pilot(self):
        review = self.spec.review
        return review is not None and review.repair_rounds is not None

    def admits_live(self, spec):
        """True only for the exact rung-zero build, reviewer or pilot attempt prepared."""
        review = spec.review
        supported = (
            review is None
            or (
                review.arm == "calibration"
                and review.builder_requests == 0
                and len(review.reviewer_models) == 1
            )
            or (review.repair_rounds is not None and review.arm in ("single", "solo", "full"))
        )
        return bool(
            self.admitted_binding
            and spec.mode == "night"
            and spec.rung == 0
            and supported
            and spec.binding() == self.admitted_binding
        )

    def submit(self, command, records_root, nightshift_checkout, config_path, *, runner=subprocess.run):
        """Submit a validated one-off job through Nightshift using private scratch."""
        checkout = Path(nightshift_checkout).resolve(strict=True)
        config = Path(config_path).resolve(strict=True)
        root = Path(records_root).resolve(strict=True)
        if not checkout.is_dir() or not root.is_dir() or not config.is_file():
            raise ValueError("explicit Nightshift checkout, config, and records directory required")
        if os.stat(root).st_mode & 0o077:
            raise ValueError("records directory must be private")
        spec, data = self.prepare(command)
        job_file = root / f".nightshift-{self.spec.attempt_id}.toml"
        fd = os.open(job_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(job_toml(data).encode())
                stream.flush()
                os.fsync(stream.fileno())
            result = runner(
                ["python3", "-m", "nightshift.submit", str(job_file), "--config", str(config)],
                cwd=checkout,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError("Nightshift rejected the Playground submission")
            return spec, result.stdout
        finally:
            job_file.unlink(missing_ok=True)

    def memory(self):
        return self.host.memory()

    def priority(self):
        base = self.host.priority()
        try:
            self._check()
        except Stop:
            return replace(base, night_admitted=False)
        return base
