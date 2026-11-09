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
    def __init__(self, reason: str, outcome: str = "failed"):
        super().__init__(reason)
        self.reason, self.outcome = reason, outcome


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


class Guard:
    def __init__(self, spec: Spec, clock, host, gateway, emit, lease, reviewer=None):
        self.spec, self.clock, self.host, self.gateway = spec, clock, host, gateway
        self.reviewer = reviewer
        self.emit, self.lease = emit, lease
        self.started = clock.monotonic()
        self.swaps = []
        self.last_sample = None

    def check(self, *, admission=False, request=False):
        now, mono = self.clock.now(), self.clock.monotonic()
        if self.lease.reason:
            raise Stop(self.lease.reason, "operational_abort")
        if mono - self.started >= self.spec.limits.elapsed_seconds - CLEANUP_SECONDS:
            raise Stop("elapsed_limit")
        now_utc = utc_instant(now)
        window_start_utc = utc_instant(self.spec.window_start)
        window_end_utc = utc_instant(self.spec.window_end)
        if not window_start_utc <= now_utc < window_end_utc:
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
        if not math.isfinite(p.at) or not 0 <= mono - p.at <= 5 or not p.known:
            raise Stop("priority_unknown", "setup_failure")
        countdown = p.protected_in_seconds
        if (
            countdown is not None
            and not math.isfinite(countdown)
            and not p.captain_active
            and not p.protected_active
        ):
            self.lease.close("priority_unknown", mono)
            raise Stop("priority_unknown", "setup_failure")
        effective_countdown = countdown - (mono - p.at) if countdown is not None else None
        reason = None
        if p.captain_active:
            reason = "captain_activity"
        elif not p.lease_valid:
            reason = "lease_lost"
        elif p.eval_35b_active:
            reason = "35b_eval"
        elif p.protected_active or (effective_countdown is not None and effective_countdown <= 10):
            reason = "protected_job"
        elif self.spec.mode == "day" and not (p.standup_finished and p.handback_recorded):
            reason = "morning_not_ready"
        elif self.spec.mode == "night" and not p.night_admitted:
            reason = "night_admission_lost"
        if reason:
            signal_at = p.captain_at if reason == "captain_activity" else mono
            if signal_at is not None and (not math.isfinite(signal_at) or signal_at > mono):
                signal_at = None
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
            nums = (m.at, m.free_gib, m.swap_gib, m.own_gib, m.tool_gib, m.awake_seconds)
            if any(not math.isfinite(v) or v < 0 for v in nums):
                raise Stop("invalid_reading", "setup_failure" if admission else "failed")
            self.emit("memory", vars(m))
            if not 0 <= mono - m.at <= 5:
                raise Stop("stale_reading", "setup_failure" if admission else "failed")
            outcome = "operational_abort" if m.cause == "external" else "failed"
            if admission:
                outcome = "setup_failure"
            # An attempt's measured breach wins over simultaneous external pressure.
            tenant = getattr(self.host, "host", self.host)
            own_limit = getattr(tenant, "peak_gib", TOOLS_GIB + MODEL_GROWTH_GIB)
            if m.own_gib > own_limit:
                raise Stop("own_memory_limit")
            if m.tool_gib > self.spec.limits.tool_gib:
                raise Stop("tool_memory_limit")
            if m.pressure != "normal":
                raise Stop("memory_pressure", outcome)
            if not m.mains:
                raise Stop("mains_lost", "setup_failure" if admission else "operational_abort")
            if m.free_gib < (RESERVE_GIB + TOOLS_GIB + MODEL_GROWTH_GIB if admission else RESERVE_GIB):
                raise Stop("memory_headroom", outcome)
            awake_remaining = m.awake_seconds - (mono - m.at)
            if admission and awake_remaining < self.spec.limits.elapsed_seconds:
                raise Stop("awake_not_guaranteed", "setup_failure")
            latest_swap_at = max(m.at, max((t for t, _, _ in self.swaps), default=m.at))
            self.swaps = [
                (t, v, cause) for t, v, cause in self.swaps if latest_swap_at - t <= SWAP_HISTORY_SECONDS
            ]
            swap_causes = [
                (m.cause if m.at >= t else cause)
                for t, v, cause in self.swaps
                if abs(m.at - t) <= SWAP_WINDOW_SECONDS
                and (m.swap_gib - v if m.at >= t else v - m.swap_gib) >= 0.5
            ]
            if swap_causes:
                swap_outcome = (
                    "setup_failure"
                    if admission
                    else (
                        "operational_abort" if all(cause == "external" for cause in swap_causes) else "failed"
                    )
                )
                raise Stop("swap_growth", swap_outcome)
            self.swaps.append((m.at, m.swap_gib, m.cause))

        if sampled:
            if self.gateway.identity() != (self.spec.profile_hash, self.spec.models):
                raise Stop("configuration_drift", "setup_failure")
            review = self.spec.review
            if review is not None and review.reviewer_models:
                expected = (review.reviewer_profile_hash, review.reviewer_models)
                if self.reviewer is None or self.reviewer.identity() != expected:
                    raise Stop("configuration_drift", "setup_failure")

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
