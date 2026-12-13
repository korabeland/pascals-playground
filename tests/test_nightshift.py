"""Synthetic scheduler replay at the public runner boundary, never live jobs."""

from datetime import datetime

import pytest
import tomllib

from conftest import FakeAdmission
from playground.gates import EASTERN, Stop
from playground.nightshift import ProtectedJob


@pytest.mark.parametrize("aux,ceiling", [(0, 35), (9, 35), (12, 32), (42, 2)])
def test_tenant__live_aux_changes_ceiling__uses_reserved_floor(tenant_rig, aux, ceiling):
    rules = FakeAdmission(aux=aux)
    tenant, _, _ = tenant_rig(rules=rules)
    spec, data = tenant.prepare(["/usr/bin/false"])
    assert rules.ceiling == ceiling
    assert data["job"]["peak_gb"] == 2
    assert spec.admission_reference.startswith("nightshift-build-only:")


def test_tenant__reviewer_calibration__declares_only_its_reviewer_model(tenant_rig, tmp_path):
    from dataclasses import replace
    from pathlib import Path
    from types import SimpleNamespace

    from playground.contracts import Approval, Review
    from playground.nightshift import Tenant, rung_binding

    tenant, clock, _ = tenant_rig(rung=0, peak_gib=24)
    review = Review(
        "calibration",
        builder_requests=0,
        reviewer_requests=6,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("qwen3.8:27b-dflash2-nvfp4-64k", "reviewer-digest"),),
    )
    spec = replace(tenant.spec, review=review)
    spec = replace(
        spec,
        approval=Approval("approved-calibration", spec.window_start, "captain", rung_binding(spec)),
    )
    calibration = Tenant(clock, tenant.host, tenant.rules, tenant.schedule, spec, peak_gib=24)

    admitted, job = calibration.prepare(["/usr/bin/false"])

    assert job["job"]["models"] == ["qwen3.8:27b-dflash2-nvfp4-64k"]
    assert admitted.admission_reference.startswith("nightshift-reviewer-calibration:")
    assert calibration.admits_live(admitted)

    records_root = tmp_path / "private"
    records_root.mkdir(mode=0o700)
    nightshift = tmp_path / "nightshift"
    nightshift.mkdir()
    config = tmp_path / "nightshift.toml"
    config.write_text("[nightshift]\n")
    submitted = []

    def submit(command, **kwargs):
        submitted.append((command, Path(command[3]).read_text()))
        return SimpleNamespace(returncode=0, stdout="accepted")

    submitted_spec, output = calibration.submit(
        ["python3", "-m", "playground.calibrate"],
        records_root,
        nightshift,
        config,
        runner=submit,
    )
    assert submitted_spec.review.reviewer_models == review.reviewer_models
    assert output == "accepted"
    assert submitted[0][0][0:3] == ["python3", "-m", "nightshift.submit"]
    assert tomllib.loads(submitted[0][1])["job"]["models"] == ["qwen3.8:27b-dflash2-nvfp4-64k"]


@pytest.mark.parametrize(
    "changes",
    [
        {"captain_pending": True},
        {"captain_active": True},
        {"known": False},
        {"owners": frozenset({"nightshift"})},
        {"at": -6},
        {"dawn_ok": False},
        {"phase": "DAY"},
        {"jobs": (ProtectedJob("launchd", "invalid-countdown", starts_in_seconds=float("nan")),)},
    ],
)
def test_tenant__unsafe_snapshot__no_job_or_request(tenant_rig, changes):
    tenant, _, run = tenant_rig(state_changes=[(0, changes)])
    with pytest.raises(Stop):
        run()
    assert tenant.closed


REAL_MORNING_IDLE_LAUNCHD = (
    "com.hermes.pascal-heartbeat",
    "com.perian.crew-keepalive",
    "com.perian.scheduler",
    "com.gbrain.autopilot",
    "local.atb.snapshot",
    "com.korab.career-ops.scan",
)


def test_tenant__real_morning_idle_launchd_schedule__admitted(tenant_rig):
    jobs = tuple(
        ProtectedJob("launchd", name, active=False, starts_in_seconds=0.0)
        for name in REAL_MORNING_IDLE_LAUNCHD
    ) + (
        ProtectedJob("launchd", "homebrew.mxcl.postgresql@17", active=True),
        ProtectedJob("launchd", "no-mistakes.daemon", active=True),
    )
    tenant, _, _ = tenant_rig(state_changes=[(0, {"jobs": jobs})])

    tenant.prepare(["/usr/bin/false"])

    assert tenant.admitted_binding is not None


@pytest.mark.parametrize(
    "extra_job",
    [
        ProtectedJob("launchd", "genuinely-imminent", active=False, starts_in_seconds=10.0),
        ProtectedJob("launchd", "running-non-service", active=True, starts_in_seconds=30.0),
        ProtectedJob("hermes", "zero-countdown-non-launchd", active=False, starts_in_seconds=0.0),
    ],
)
def test_tenant__real_morning_idle_schedule_with_protected_job__refused(tenant_rig, extra_job):
    jobs = tuple(
        ProtectedJob("launchd", name, active=False, starts_in_seconds=0.0)
        for name in REAL_MORNING_IDLE_LAUNCHD
    ) + (
        ProtectedJob("launchd", "homebrew.mxcl.postgresql@17", active=True),
        ProtectedJob("launchd", "no-mistakes.daemon", active=True),
        extra_job,
    )
    tenant, _, _ = tenant_rig(state_changes=[(0, {"jobs": jobs})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


def test_tenant__always_on_services__admitted(tenant_rig):
    services = (
        ProtectedJob("launchd", "homebrew.mxcl.postgresql@17", active=True),
        ProtectedJob("launchd", "no-mistakes.daemon", active=True),
        ProtectedJob("launchd", "com.gbrain.autopilot", active=True),
    )
    tenant, _, _ = tenant_rig(state_changes=[(0, {"jobs": services})])

    tenant.prepare(["/usr/bin/false"])

    assert tenant.admitted_binding is not None


def test_tenant__nightshift_exemptions__admit_live_pilot(tenant_rig):
    from playground.contracts import Review

    review = Review(
        "full",
        builder_requests=4,
        reviewer_requests=1,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("reviewer-model", "digest"),),
        repair_rounds=1,
    )
    jobs = (
        ProtectedJob("nightshift", "supervisor", active=True, starts_in_seconds=None),
        ProtectedJob("nightshift", "foreman-tick", active=False, starts_in_seconds=0),
        ProtectedJob("nightshift", "watchdog", active=False, starts_in_seconds=0),
    )
    tenant, _, _ = tenant_rig(rung=0, review=review, state_changes=[(0, {"jobs": jobs})])

    admitted, _ = tenant.prepare(["/usr/bin/false"])
    assert tenant.admits_live(admitted)
    assert tenant.priority().night_admitted


def test_tenant__replayed_2201_nightshift_occupancy__admits_pilot(tenant_rig):
    import json
    from pathlib import Path

    snapshot = json.loads((Path(__file__).parent / "fixtures/nightshift-2026-12-08-2201.json").read_text())
    jobs = tuple(
        ProtectedJob(item["owner"], item["name"], item["active"], item["starts_in_seconds"])
        for item in snapshot["jobs"]
    )
    assert {job.name for job in jobs} == {
        "foreman-tick",
        "watchdog",
        "window-open",
        "supervisor",
        "sunrise",
        "digest",
    }
    tenant, _, _ = tenant_rig(rung=0, review=_full_pilot_review(), state_changes=[(0, {"jobs": jobs})])

    admitted, _ = tenant.prepare(["/usr/bin/false"])

    assert tenant.admits_live(admitted)
    assert tenant.priority().night_admitted


@pytest.mark.parametrize(
    "job",
    [
        ProtectedJob("nightshift", "window-open", active=True, starts_in_seconds=0),
        ProtectedJob("nightshift", "sunrise", active=False, starts_in_seconds=5),
    ],
)
def test_tenant__nightshift_active_or_nonzero_countdown__still_refused(tenant_rig, job):
    tenant, _, _ = tenant_rig(rung=0, review=_full_pilot_review(), state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


def _full_pilot_review():
    from playground.contracts import Review

    return Review(
        "full",
        builder_requests=4,
        reviewer_requests=1,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("reviewer-model", "digest"),),
        repair_rounds=1,
    )


def test_tenant__pilot_arm_under_nightshift__active_foreman_tick_admitted(tenant_rig, monkeypatch):
    monkeypatch.setenv("NIGHTSHIFT_PYTHON", "/opt/homebrew/bin/python3")
    job = ProtectedJob("nightshift", "foreman-tick", active=True, starts_in_seconds=None)
    tenant, _, _ = tenant_rig(rung=0, review=_full_pilot_review(), state_changes=[(0, {"jobs": (job,)})])

    admitted, _ = tenant.prepare(["/usr/bin/false"])

    assert tenant.admits_live(admitted)
    assert tenant.priority().night_admitted


def test_tenant__pilot_arm_started_by_hand__active_foreman_tick_refused(tenant_rig, monkeypatch):
    monkeypatch.delenv("NIGHTSHIFT_PYTHON", raising=False)
    job = ProtectedJob("nightshift", "foreman-tick", active=True, starts_in_seconds=None)
    tenant, _, _ = tenant_rig(rung=0, review=_full_pilot_review(), state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job") as refusal:
        tenant.prepare(["/usr/bin/false"])
    assert refusal.value.blocking == [
        {"owner": "nightshift", "label": "foreman-tick", "active": True, "starts_in_seconds": None}
    ]


@pytest.mark.parametrize(
    "job",
    [
        ProtectedJob("nightshift", "watchdog", active=True),
        ProtectedJob("nightshift", "window-open", active=True),
        ProtectedJob("nightshift", "sunrise", active=True),
        ProtectedJob("nightshift", "digest", active=True),
        ProtectedJob("nightshift", "foreman-tick", active=True, starts_in_seconds=30),
        ProtectedJob("launchd", "scheduled-running", active=True, starts_in_seconds=30),
        ProtectedJob("perian", "brain-sync", active=True),
        ProtectedJob("hermes", "cron", active=True),
    ],
)
def test_tenant__pilot_arm_under_nightshift__other_active_jobs_still_refused(tenant_rig, monkeypatch, job):
    monkeypatch.setenv("NIGHTSHIFT_PYTHON", "/opt/homebrew/bin/python3")
    tenant, _, _ = tenant_rig(rung=0, review=_full_pilot_review(), state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


def test_tenant__non_pilot_under_nightshift__active_foreman_tick_still_refused(tenant_rig, monkeypatch):
    monkeypatch.setenv("NIGHTSHIFT_PYTHON", "/opt/homebrew/bin/python3")
    job = ProtectedJob("nightshift", "foreman-tick", active=True, starts_in_seconds=None)
    tenant, _, _ = tenant_rig(state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


@pytest.mark.parametrize("name", ["aux-watchdog", "stall-alert"])
def test_tenant__pilot_perian_job_active__refuses_at_preparation(tenant_rig, name):
    from playground.contracts import Review

    review = Review(
        "full",
        builder_requests=4,
        reviewer_requests=1,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("reviewer-model", "digest"),),
        repair_rounds=1,
    )
    job = ProtectedJob("perian", name, active=True)
    tenant, _, _ = tenant_rig(rung=0, review=review, state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


@pytest.mark.parametrize("name", ["aux-watchdog", "stall-alert"])
def test_tenant__pilot_perian_job_becomes_active__priority_stops_arm(tenant_rig, name):
    from playground.contracts import Review

    review = Review(
        "single",
        builder_requests=4,
        reviewer_requests=0,
        comparison_reviewer_models=(("reviewer-model", "digest"),),
        comparison_reviewer_profile_hash="reviewer-profile",
        repair_rounds=0,
    )
    imminent = ProtectedJob("perian", name, active=False, starts_in_seconds=5)
    active = ProtectedJob("perian", name, active=True)
    tenant, clock, _ = tenant_rig(
        rung=0,
        review=review,
        state_changes=[(0, {"jobs": (imminent,)}), (5, {"jobs": (active,)})],
    )

    admitted, _ = tenant.prepare(["/usr/bin/false"])
    assert tenant.admits_live(admitted)
    assert tenant.priority().night_admitted
    clock.sleep(5)
    assert not tenant.priority().night_admitted
    assert tenant.closed == "protected_job"


@pytest.mark.parametrize("name", ["aux-watchdog", "stall-alert"])
def test_tenant__pilot_perian_overdue_snapshot__refused_at_preparation(tenant_rig, name):
    from playground.contracts import Review

    review = Review(
        "full",
        builder_requests=4,
        reviewer_requests=1,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("reviewer-model", "digest"),),
        repair_rounds=1,
    )
    job = ProtectedJob("perian", name, active=False, starts_in_seconds=0.2)
    tenant, _, _ = tenant_rig(
        rung=0,
        review=review,
        state_changes=[(0, {"jobs": (job,), "at": -0.5})],
    )

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


@pytest.mark.parametrize("name", ["aux-watchdog", "stall-alert"])
def test_tenant__pilot_perian_overdue_snapshot__priority_stops_arm(tenant_rig, name):
    from playground.contracts import Review

    review = Review(
        "full",
        builder_requests=4,
        reviewer_requests=1,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("reviewer-model", "digest"),),
        repair_rounds=1,
    )
    imminent = ProtectedJob("perian", name, active=False, starts_in_seconds=5)
    overdue = ProtectedJob("perian", name, active=False, starts_in_seconds=0.2)
    tenant, clock, _ = tenant_rig(
        rung=0,
        review=review,
        state_changes=[
            (0, {"jobs": (imminent,)}),
            (5, {"jobs": (overdue,), "at": 4.7}),
        ],
    )

    admitted, _ = tenant.prepare(["/usr/bin/false"])
    assert tenant.admits_live(admitted)
    assert tenant.priority().night_admitted
    clock.sleep(5)
    assert not tenant.priority().night_admitted
    assert tenant.closed == "protected_job"


@pytest.mark.parametrize("name", ["aux-watchdog", "stall-alert"])
def test_tenant__reviewer_calibration_perian_job__still_protected(tenant_rig, name):
    from playground.contracts import Review

    review = Review(
        "calibration",
        builder_requests=0,
        reviewer_requests=6,
        reviewer_profile_hash="reviewer-profile",
        reviewer_models=(("reviewer-model", "digest"),),
    )
    for active, countdown in ((False, 5), (True, None)):
        job = ProtectedJob("perian", name, active=active, starts_in_seconds=countdown)
        tenant, _, _ = tenant_rig(
            rung=0,
            review=review,
            peak_gib=24,
            state_changes=[(0, {"jobs": (job,)})],
        )
        with pytest.raises(Stop, match="protected_job"):
            tenant.prepare(["/usr/bin/false"])


@pytest.mark.parametrize(
    "job",
    [
        ProtectedJob("launchd", "scheduled-running", active=True, starts_in_seconds=30),
        ProtectedJob("launchd", "scheduled-soon", active=False, starts_in_seconds=9),
    ],
)
def test_tenant__scheduled_protected_job__refused_at_admission(tenant_rig, job):
    tenant, _, _ = tenant_rig(state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


@pytest.mark.parametrize("owner", ["hermes", "perian", "nightshift"])
def test_tenant__active_job_without_countdown__refused_at_admission(tenant_rig, owner):
    job = ProtectedJob(owner, "active-job", active=True)
    tenant, _, _ = tenant_rig(state_changes=[(0, {"jobs": (job,)})])

    with pytest.raises(Stop, match="protected_job"):
        tenant.prepare(["/usr/bin/false"])


# Complete definition-only inventory from the approved plan. Every named owner
# receives an approaching and an active conflict replay. These are synthetic
# occupancy signals, not a live timer collector or loaded-launchd parity proof.
PROTECTED = {
    "hermes": [
        "Easton seen-log reconciler",
        "Easton MD Daily Discovery",
        "pascal-standup",
        "Local LLM News Digest (script)",
    ],
    "perian": [
        "aux-watchdog",
        "stall-alert",
        "brain-sync",
        "brain-digest",
        "improvement-feeder",
        "qmd-reindex",
        "health-check",
        "weekly-report",
        "eval-regression",
    ],
    "launchd": [
        "ai.hermes.gateway",
        "com.hermes.pascal-heartbeat",
        "com.perian.crew-keepalive",
        "com.perian.scheduler",
        "com.perian.ollama-env",
        "ai.nightshift.dawn-wake-rearm",
        "com.gbrain.autopilot",
        "no-mistakes.daemon",
        "local.atb.snapshot",
        "com.korab.career-ops.scan",
        "com.korab.korabeland.pageview-export",
        "homebrew.mxcl.postgresql@17",
        "com.google.GoogleUpdater.wake",
        "com.google.ai_edge.foresight.refresh_calendar_events",
    ],
    "nightshift": [
        "foreman-tick",
        "watchdog",
        "window-open",
        "supervisor",
        "sunrise",
        "digest",
        "digest-fallback",
    ],
}


@pytest.mark.parametrize(
    "owner,name", [(owner, name) for owner, names in PROTECTED.items() for name in names]
)
@pytest.mark.parametrize("active", [False, True])
def test_tenant__protected_owner_boundary__preempts_only_playground(tenant_rig, owner, name, active):
    job = ProtectedJob(owner, name, active=active, starts_in_seconds=30 if active else 10)
    _, _, run = tenant_rig(state_changes=[(1, {"jobs": (job,)})])
    result, _ = run()
    assert result["outcome"]["kind"] == "night_admission_lost", (owner, name)
    assert result["outcome"]["status"] == "operational_abort"
    cancellation = next(e["data"] for e in result["log"] if e["kind"] == "cancellation")
    assert cancellation["target_met"] and cancellation["request_ack"]
    assert result["resources"]["requests"] == 1
    assert result["resources"]["elapsed_seconds"] <= 3


def test_tenant__active_job_without_countdown__preempts_only_playground(tenant_rig):
    job = ProtectedJob("hermes", "cron", active=True)
    _, _, run = tenant_rig(state_changes=[(1, {"jobs": (job,)})])
    result, _ = run()
    assert result["outcome"]["kind"] == "night_admission_lost"
    assert result["outcome"]["status"] == "operational_abort"
    assert result["resources"]["requests"] == 1


@pytest.mark.parametrize("changes", [{"captain_pending": True}, {"dawn_ok": False}, {"known": False}])
def test_tenant__midrun_priority_or_handback_failure__cancels(tenant_rig, changes):
    _, _, run = tenant_rig(state_changes=[(1, changes)])
    result, _ = run()
    assert result["outcome"]["status"] == "operational_abort"
    assert any(e["kind"] == "cancellation" and e["data"]["target_met"] for e in result["log"])


@pytest.mark.parametrize("hour,minute", [(21, 30), (6, 0), (6, 15), (6, 30)])
def test_tenant__cutoff_and_sunrise_window__refuses(tenant_rig, hour, minute):
    _, _, run = tenant_rig(at=datetime(2026, 11, 6, hour, minute, tzinfo=EASTERN))
    with pytest.raises(Stop, match="night_window"):
        run()


def test_tenant__clock_crosses_six__sticky_refusal(tenant_rig):
    tenant, clock, _ = tenant_rig(at=datetime(2026, 11, 6, 5, 59, tzinfo=EASTERN))
    tenant.prepare(["/usr/bin/false"])
    clock.sleep(60)
    assert not tenant.priority().night_admitted
    clock.sleep(16 * 3600)
    assert not tenant.priority().night_admitted


@pytest.mark.parametrize("rung", [0, 1])
def test_tenant__identical_attempt_after_restart__refused_as_repeat(tenant_rig, rig, rung):
    _, _, first = tenant_rig(attempt_id="first", rung=rung)
    first()
    _, _, second = tenant_rig(attempt_id="second", rung=rung)
    result, _ = second()
    assert result["outcome"]["kind"] == "night_repeat"
    assert result["resources"]["requests"] == 0


def test_tenant__admission_lost__never_reopens(tenant_rig):
    class CountingAdmission(FakeAdmission):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.gathers = 0

        def gather(self, job, deadline):
            self.gathers += 1
            return super().gather(job, deadline)

    active = ProtectedJob("hermes", "scheduled-job", active=True)
    rules = CountingAdmission()
    tenant, clock, _ = tenant_rig(state_changes=[(5, {"jobs": (active,)}), (10, {"jobs": ()})], rules=rules)
    tenant.prepare(["/usr/bin/false"])
    assert rules.gathers == 1
    assert tenant.priority().night_admitted
    assert rules.gathers == 1

    clock.sleep(5)
    assert not tenant.priority().night_admitted
    assert tenant.closed == "protected_job"
    assert rules.gathers == 1
    clock.sleep(5)
    assert not tenant.priority().night_admitted

    resident_builder = CountingAdmission(available=False)
    refused, _, _ = tenant_rig(rules=resident_builder)
    with pytest.raises(Stop, match="night_admission_lost"):
        refused.prepare(["/usr/bin/false"])
    assert resident_builder.gathers == 1


def test_tenant__rung_approval_reused_next_night__changed_inputs_refused(tenant_rig):
    from dataclasses import replace
    from datetime import timedelta

    from playground.nightshift import Tenant

    first, _, _ = tenant_rig()
    later, clock, _ = tenant_rig(at=datetime(2026, 11, 6, 22, tzinfo=EASTERN))
    reused = replace(later.spec, approval=first.spec.approval)
    Tenant(clock, later.host, later.rules, later.schedule, reused, peak_gib=2).prepare(["/usr/bin/false"])
    for change in (
        {"brief": "unapproved"},
        {"rung": 2},
        {"profile": "other-profile"},
        {"profile_hash": "other-profile-hash"},
        {"models": (("fake-local", "other-digest"),)},
        {"limits": replace(reused.limits, requests=reused.limits.requests + 1)},
    ):
        with pytest.raises(ValueError, match="captain-approved"):
            Tenant(clock, later.host, later.rules, later.schedule, replace(reused, **change), peak_gib=2)
    feedback_retry = replace(reused, previous_errors=("correct the parser boundary",))
    Tenant(clock, later.host, later.rules, later.schedule, feedback_retry, peak_gib=2).prepare(
        ["/usr/bin/false"]
    )
    assert reused.window_start == first.spec.window_start + timedelta(days=1)


def test_tenant__civil_cutoff_during_pending_request__runner_cancels(tenant_rig):
    tenant, clock, run = tenant_rig(at=datetime(2026, 11, 6, 5, 58, tzinfo=EASTERN))
    schedule = tenant.schedule

    def crossing():
        # A wall-clock correction reaches dawn while monotonic time remains
        # within the attempt cap. The pending request must still be cancelled.
        if clock.monotonic() >= 1:
            from datetime import timedelta

            clock.origin += timedelta(minutes=2)
        return schedule()

    tenant.schedule = crossing
    result, _ = run()
    assert result["outcome"]["status"] == "operational_abort"
    assert result["outcome"]["kind"] in {"night_window", "night_admission_lost"}
    assert any(e["kind"] == "cancellation" and e["data"]["request_ack"] for e in result["log"])
