"""Fail-closed admission, monitored limits and a sticky request lease."""

from __future__ import annotations

import math
import threading
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from .contracts import Spec, utc_instant

EASTERN = ZoneInfo("America/New_York")
RESERVE_GIB = 4
TOOLS_GIB = 4
MODEL_GROWTH_GIB = 6
SWAP_WINDOW_SECONDS = 30
SWAP_HISTORY_SECONDS = SWAP_WINDOW_SECONDS + 5
SAMPLE_SECONDS = 0.25  # Also bounds fake-service cancellation detection.
CLEANUP_SECONDS = 2


class Stop(Exception):
    def __init__(self, reason: str, outcome: str = "failed", *, blocking=None):
        super().__init__(reason)
        self.reason, self.outcome = reason, outcome
        self.blocking = blocking


class Lease:
    """Closing and submitting share a lock: a closed lease cannot submit work."""

    def __init__(self):
        self._lock = threading.RLock()
        self.reason = None
        self.signal_at = None
        self._cancellers = []

    def close(self, reason, signal_at=None):
        with self._lock:
            if self.reason is None:
                self.reason = reason
                self.signal_at = signal_at
                for cancel in self._cancellers:
                    cancel()

    def admit(self, start, cancel):
        with self._lock:
            if self.reason is not None:
                raise Stop(self.reason, "operational_abort")
            # Register before starting, so immediate replies cannot reopen admission.
            self._cancellers.append(cancel)
            start()


def night_key(now):
    local = now.astimezone(EASTERN)
    return (local.date() - timedelta(days=local.hour < 6)).isoformat()


def warning_reading_allowed(reading, request_at, reply_at=None, *, loading=False):
    data = dict(reading) if isinstance(reading, dict) else vars(reading)
    measured_at = data.get("pressure_at")
    if measured_at is None:
        measured_at = data["at"]
    return (
        request_at is not None
        and (loading or reply_at is not None)
        and measured_at >= request_at
        and (reply_at is None or measured_at < reply_at)
    )


class Guard:
    def __init__(self, spec: Spec, clock, host, gateway, emit, lease, reviewer=None):
        self.spec, self.clock, self.host, self.gateway = spec, clock, host, gateway
        self.reviewer = reviewer
        self.emit, self.lease = emit, lease
        self.started = clock.monotonic()
        self.swaps = []
        self.last_sample = None
        self.builder_loading = False
        self.builder_request_at = None
        self.builder_reply_at = None

    @staticmethod
    def window_open(spec, now):
        now_utc = utc_instant(now)
        return utc_instant(spec.window_start) <= now_utc < utc_instant(spec.window_end)

    @staticmethod
    def priority_state(spec, priority, mono):
        try:
            known_time = math.isfinite(priority.at) and 0 <= mono - priority.at <= 5
        except (TypeError, ValueError):
            known_time = False
        if not priority.known or not known_time:
            raise Stop("priority_unknown", "setup_failure")
        countdown = priority.protected_in_seconds
        try:
            invalid_countdown = countdown is not None and not math.isfinite(countdown)
        except (TypeError, ValueError):
            invalid_countdown = True
        if invalid_countdown and not priority.captain_active and not priority.protected_active:
            raise Stop("priority_unknown", "setup_failure")
        effective_countdown = (
            countdown - (mono - priority.at) if countdown is not None and not invalid_countdown else None
        )
        reason = None
        if priority.captain_active:
            reason = "captain_activity"
        elif not priority.lease_valid:
            reason = "lease_lost"
        elif priority.eval_35b_active:
            reason = "35b_eval"
        elif priority.protected_active or (effective_countdown is not None and effective_countdown <= 10):
            reason = "protected_job"
        elif spec.mode == "day" and not (priority.standup_finished and priority.handback_recorded):
            reason = "morning_not_ready"
        elif spec.mode == "night" and not priority.night_admitted:
            reason = "night_admission_lost"
        signal_at = priority.captain_at if reason == "captain_activity" else mono
        try:
            if signal_at is not None and (not math.isfinite(signal_at) or signal_at > mono):
                signal_at = None
        except (TypeError, ValueError):
            signal_at = None
        return reason, signal_at

    @staticmethod
    def valid_reading(reading):
        keys = ("at", "free_gib", "swap_gib", "own_gib", "tool_gib", "awake_seconds")
        try:
            values = (
                tuple(reading[key] for key in keys)
                if isinstance(reading, dict)
                else tuple(getattr(reading, key) for key in keys)
            )
            pressure_at = (
                reading.get("pressure_at")
                if isinstance(reading, dict)
                else getattr(reading, "pressure_at", None)
            )
            if pressure_at is not None and (not math.isfinite(pressure_at) or pressure_at < 0):
                return False
            return all(math.isfinite(value) and value >= 0 for value in values)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def validate_reading(
        spec,
        reading,
        mono,
        *,
        admission=False,
        swaps,
        emit,
        builder_loading=False,
        builder_request_at=None,
        builder_reply_at=None,
        builder_request_failed=False,
    ):
        if not Guard.valid_reading(reading):
            raise Stop("invalid_reading", "setup_failure" if admission else "failed")
        data = dict(reading) if isinstance(reading, dict) else vars(reading)
        emit("memory", data)
        at = data["at"]
        outcome = "operational_abort" if data.get("cause") == "external" else "failed"
        if admission:
            outcome = "setup_failure"
        if not 0 <= mono - at <= 5:
            raise Stop("stale_reading", "setup_failure" if admission else "failed")
        if data["own_gib"] > TOOLS_GIB + MODEL_GROWTH_GIB:
            raise Stop("own_memory_limit")
        if data["tool_gib"] > spec.limits.tool_gib:
            raise Stop("tool_memory_limit")
        pressure = data.get("pressure")
        # While the builder model loads (its first request up to its first reply) macOS may report
        # "warning"; that alone is not a stop. "critical", any other reading, and every other time
        # (admission included) still need "normal".
        warning_during_load = not admission and pressure == "warning" and warning_reading_allowed(
            data, builder_request_at, builder_reply_at, loading=builder_loading
        )
        failed_request_warning = builder_request_failed and pressure == "warning"
        if pressure != "normal" and not (warning_during_load or failed_request_warning):
            raise Stop("memory_pressure", outcome)
        if not data.get("mains"):
            raise Stop("mains_lost", "setup_failure" if admission else "operational_abort")
        if data["free_gib"] < (RESERVE_GIB + TOOLS_GIB + MODEL_GROWTH_GIB if admission else RESERVE_GIB):
            raise Stop("memory_headroom", outcome)
        awake_remaining = data["awake_seconds"] - (mono - at)
        if admission and awake_remaining < spec.limits.elapsed_seconds:
            raise Stop("awake_not_guaranteed", "setup_failure")
        latest_swap_at = max(at, max((sample_at for sample_at, _, _ in swaps), default=at))
        swaps[:] = [
            (sample_at, value, cause)
            for sample_at, value, cause in swaps
            if latest_swap_at - sample_at <= SWAP_HISTORY_SECONDS
        ]
        swap_causes = [
            (data.get("cause", "unknown") if at >= sample_at else cause)
            for sample_at, value, cause in swaps
            if abs(at - sample_at) <= SWAP_WINDOW_SECONDS
            and (data["swap_gib"] - value if at >= sample_at else value - data["swap_gib"]) >= 0.5
        ]
        if swap_causes:
            swap_outcome = (
                "setup_failure"
                if admission
                else ("operational_abort" if all(cause == "external" for cause in swap_causes) else "failed")
            )
            raise Stop("swap_growth", swap_outcome)
        swaps.append((at, data["swap_gib"], data.get("cause", "unknown")))

    def check(self, *, admission=False, request=False):
        now, mono = self.clock.now(), self.clock.monotonic()
        if self.lease.reason:
            raise Stop(self.lease.reason, "operational_abort")
        if mono - self.started >= self.spec.limits.elapsed_seconds - CLEANUP_SECONDS:
            raise Stop("elapsed_limit")
        now_utc = utc_instant(now)
        window_end_utc = utc_instant(self.spec.window_end)
        if not self.window_open(self.spec, now):
            raise Stop("window_closed", "setup_failure" if admission else "operational_abort")
        local = now.astimezone(EASTERN)
        minutes = local.hour * 60 + local.minute + local.second / 60
        if self.spec.mode == "day":
            if not 435 <= minutes < 1290:
                raise Stop("day_window", "setup_failure" if admission else "operational_abort")
        elif not (minutes >= 1320 or minutes < 360):
            raise Stop("night_window", "setup_failure" if admission else "operational_abort")

        p = self.host.priority()
        mono = self.clock.monotonic()
        try:
            reason, signal_at = self.priority_state(self.spec, p, mono)
        except Stop as stop:
            if stop.reason == "priority_unknown":
                self.lease.close("priority_unknown", mono)
            raise
        if reason:
            self.lease.close(reason, signal_at)
            raise Stop(reason, "setup_failure" if admission else "operational_abort")

        if admission:
            # Reserve the full cap including cleanup before the civil cutoff.
            cutoff = local.replace(
                hour=21 if self.spec.mode == "day" else 6,
                minute=30 if self.spec.mode == "day" else 0,
                second=0,
                microsecond=0,
            )
            if self.spec.mode == "night" and minutes >= 1320:
                cutoff += timedelta(days=1)
            remaining = min(
                (cutoff.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds(),
                (window_end_utc - now_utc).total_seconds(),
            )
            if remaining < self.spec.limits.elapsed_seconds:
                raise Stop("insufficient_window", "setup_failure")

        sampled = admission or request or self.last_sample is None or mono - self.last_sample >= 2
        if sampled:
            m = self.host.memory()
            mono = self.clock.monotonic()
            self.last_sample = mono
            self.validate_reading(
                self.spec,
                m,
                mono,
                admission=admission,
                swaps=self.swaps,
                emit=self.emit,
                builder_loading=self.builder_loading,
                builder_request_at=self.builder_request_at,
                builder_reply_at=self.builder_reply_at,
            )

        if sampled:
            if self.gateway.identity() != (self.spec.profile_hash, self.spec.models):
                raise Stop("configuration_drift", "setup_failure")
            review = self.spec.review
            if review is not None and review.reviewer_models:
                expected = (review.reviewer_profile_hash, review.reviewer_models)
                if self.reviewer is None or self.reviewer.identity() != expected:
                    raise Stop("configuration_drift", "setup_failure")

    def open_builder_load(self, request_at):
        if self.builder_request_at is None:
            self.builder_request_at = request_at
            self.builder_loading = True

    def close_builder_load(self, reply_at):
        if self.builder_reply_at is None:
            self.builder_reply_at = reply_at
        self.builder_loading = False

    def fail_builder_load(self):
        self.builder_loading = False

    def approval(self):
        a = self.spec.approval
        if self.spec.mode == "night":
            if not self.spec.admission_reference:
                raise Stop("missing_night_admission", "setup_failure")
        else:
            try:
                approval_age = (
                    utc_instant(self.clock.now()) - utc_instant(a.approved_at) if a is not None else None
                )
            except (TypeError, ValueError):
                approval_age = None
            if (
                a is None
                or a.actor != "captain"
                or not a.reference
                or approval_age is None
                or not 0 <= approval_age.total_seconds() < 900
                or a.binding != self.spec.binding()
            ):
                raise Stop("approval_invalid", "setup_failure")
