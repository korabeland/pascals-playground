"""Replay the pilot arm's Nightshift admission against a saved occupancy snapshot."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from .contracts import Approval, Limits, Review, Spec
from .fakes import FakeClock, FakeHost
from .gates import EASTERN
from .nightshift import OWNERS, ScheduleState, Tenant, _parse_schedule, rung_binding


class _AdmissionRules:
    def gather(self, job, deadline):
        from types import SimpleNamespace

        return SimpleNamespace(aux_resident_gb=9, resident_total_gb=9, total_gb=48, headroom_gb=4)

    def evaluate(self, inputs):
        from types import SimpleNamespace

        return SimpleNamespace(admitted=True)

    def validate(self, data, stem, ceiling):
        return data["job"]


def check_pilot_admission(snapshot_path, arm="full"):
    """Print admission result for one pilot arm; this never contacts live services."""
    try:
        payload = json.loads(Path(snapshot_path).read_text())
        state = _parse_schedule(payload)
        if state.owners != OWNERS or not state.known:
            raise ValueError("snapshot must cover every known occupancy owner")
        start = datetime(2026, 12, 8, 22, 1, tzinfo=EASTERN)
        clock = FakeClock(start)
        state = ScheduleState(
            at=clock.monotonic(),
            owners=state.owners,
            known=state.known,
            captain_pending=state.captain_pending,
            captain_active=state.captain_active,
            dawn_ok=state.dawn_ok,
            phase=state.phase,
            jobs=state.jobs,
        )
        pilot_review = Review(
            arm,
            builder_requests=4,
            reviewer_requests=1 if arm == "full" else 0,
            reviewer_profile_hash="saved-snapshot-check" if arm == "full" else None,
            reviewer_models=(("saved-snapshot-reviewer", "snapshot"),) if arm == "full" else (),
            comparison_reviewer_models=(
                (("saved-snapshot-reviewer", "snapshot"),) if arm in ("single", "solo") else ()
            ),
            comparison_reviewer_profile_hash="saved-snapshot-check" if arm in ("single", "solo") else None,
            repair_rounds=0 if arm == "single" else 1,
        )
        spec = Spec(
            "saved-snapshot-pilot-arm",
            "night",
            0,
            "saved snapshot admission check",
            "saved snapshot admission check",
            "saved-snapshot-check",
            "snapshot",
            (("saved-snapshot-builder", "snapshot"),),
            start,
            start.replace(hour=6) + timedelta(days=1),
            Limits(request_seconds=30, elapsed_seconds=60),
            review=pilot_review,
        )
        spec = replace(spec, approval=Approval("saved-snapshot", start, "captain", rung_binding(spec)))
        tenant = Tenant(clock, FakeHost(clock), _AdmissionRules(), lambda: state, spec, peak_gib=2)
        tenant.prepare(["/usr/bin/false"])
        print("admitted")
        return 0
    except Exception as exc:
        blocking = getattr(exc, "blocking", None)
        if blocking:
            unit = blocking[0]
            print(f"blocked: {unit['owner']}/{unit['label']}")
        elif getattr(exc, "reason", None) == "protected_job":
            print("blocked: protected job")
        else:
            print(f"blocked: {exc}")
        return 1
