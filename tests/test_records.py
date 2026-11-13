import multiprocessing
import os
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest

from playground.contracts import Approval, Limits, Review, Spec, digest
from playground.records import Records
from playground.gates import Stop, night_key
from playground.reports import summary


def spec(now, name="abandoned"):
    return Spec(
        name,
        "night",
        1,
        "synthetic",
        "brief",
        "fake",
        "config",
        (("fake", "sha"),),
        now,
        now + timedelta(hours=3),
        Limits(),
        admission_reference="fake-night",
    )


def comparison_spec(now, name, arm, reviewer, reviewer_profile="reviewer-profile"):
    profile = reviewer_profile
    review = (
        Review("full", reviewer_requests=20, reviewer_profile_hash=profile, reviewer_models=reviewer)
        if arm == "full"
        else Review(
            "solo",
            builder_requests=60,
            reviewer_requests=0,
            comparison_reviewer_profile_hash=profile,
            comparison_reviewer_models=reviewer,
        )
    )
    value = replace(
        spec(now, name),
        mode="day",
        review=review,
        approval=Approval("approval-" + name, now, "captain", "binding"),
    )
    return value


def add_comparison_record(store, value, now, status):
    store.start(value, now)
    store.event(value.attempt_id, "checker", {"version": "comparison-checker"})
    store.event(value.attempt_id, "review_mode", {"mode": value.review.arm})
    store.finish(value.attempt_id, now, status, "synthetic_result")


def leave_incomplete(store, now):
    with store.claim("abandoned"):
        store.start(spec(now), now)
        store.event("abandoned", "request", {"id": "abandoned:1", "prompt": "synthetic"})
        os._exit(23)


def recover_in_process(store, now):
    store.recover(now)


def test_finalizer__owner_killed_after_start__independent_process_closes(rig):
    ctx = multiprocessing.get_context("fork")
    worker = ctx.Process(target=leave_incomplete, args=(rig.store, rig.now))
    worker.start()
    worker.join(timeout=5)
    assert worker.exitcode == 23
    finalizer = ctx.Process(target=recover_in_process, args=(rig.store, rig.now + timedelta(seconds=1)))
    finalizer.start()
    finalizer.join(timeout=5)
    assert finalizer.exitcode == 0
    record = rig.store.read("abandoned")
    assert record["outcome"]["kind"] == "incomplete_run"
    assert record["written_grade"]
    assert record["resources"]["requests"] == 1
    assert rig.store.recover(rig.now) == []


def test_finalizer__live_supervisor__does_not_close_active_record(rig):
    with rig.store.claim("abandoned"):
        rig.store.start(spec(rig.now), rig.now)
        assert rig.store.recover(rig.now) == []
        assert rig.store.read("abandoned")["outcome"] is None
    assert len(rig.store.recover(rig.now)) == 1


def test_record__closed__cannot_change_start_terminal_or_log(rig):
    result = rig()
    assert rig.store.finish("attempt-1", rig.now, "failed", "rewrite") == result
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        rig.store.event("attempt-1", "reply", {"text": "late"})
    with rig.store.connect() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE attempts SET start='{}' WHERE id='attempt-1'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE attempts SET terminal='{}' WHERE id='attempt-1'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM events WHERE id='attempt-1'")
    rig.store.correct("attempt-1", {"reason": "separate correction, never changes original"})
    assert rig.store.read("attempt-1") == result


def test_record__inside_repository_or_symlink__refuses_private_content(tmp_path):
    repository = tmp_path / "repo"
    repository.mkdir()
    with pytest.raises(ValueError, match="outside"):
        Records(repository / "records", repository)
    link = tmp_path / "link"
    link.symlink_to(repository)
    with pytest.raises(ValueError, match="outside"):
        Records(link / "records", repository)


def test_fresh_records__calibration_signoffs_are_append_only_history(rig):
    with rig.store.connect() as db:
        columns = {row[1]: row for row in db.execute("PRAGMA table_info(calibration_signoffs)")}
        assert columns["seq"][5] == 1
        assert columns["cohort_key"][5] == 0
        db.execute(
            "INSERT INTO calibration_signoffs(cohort_key, signoff) VALUES (?, ?)",
            ("same-cohort", "first"),
        )
        db.execute(
            "INSERT INTO calibration_signoffs(cohort_key, signoff) VALUES (?, ?)",
            ("same-cohort", "corrected"),
        )
        assert [row[0] for row in db.execute("SELECT signoff FROM calibration_signoffs ORDER BY seq")] == [
            "first",
            "corrected",
        ]
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE calibration_signoffs SET signoff='rewritten' WHERE seq=1")
        with pytest.raises(sqlite3.IntegrityError, match="append only"):
            db.execute("DELETE FROM calibration_signoffs WHERE seq=1")


@pytest.mark.parametrize("reason", ["builder_request_limit", "reviewer_request_limit"])
def test_finalizer__role_allowance_stops_are_resource_aborts(rig, reason):
    value = spec(rig.now, "role-limit-" + reason)
    rig.store.start(value, rig.now)

    record = rig.store.finish(value.attempt_id, rig.now, "failed", reason)

    assert record["outcome"]["resource_abort"] is True
    assert summary(record)["outcome"] == record["outcome"]


def test_approval__restart_with_same_reference__requires_fresh_approval(rig):
    first = spec(rig.now, "first")
    first = replace(first, mode="day", approval=Approval("one-approval", rig.now, "captain", "binding"))
    rig.store.start(first, rig.now)
    rig.store.reserve(first, rig.now)
    with pytest.raises(Stop, match="approval_used"):
        rig.store.reserve(replace(first, attempt_id="restart"), rig.now)


@pytest.mark.parametrize("predecessor_mode,legacy", [("day", False), ("night", True)])
def test_night_retry__same_rung_history__requires_new_correction(rig, tmp_path, predecessor_mode, legacy):
    first = spec(rig.now, "failed-predecessor")
    first = replace(
        first,
        mode=predecessor_mode,
        approval=Approval("rung-approval", rig.now, "captain", "rung-binding"),
    )
    if legacy:
        from playground.records import encode

        source = Records(tmp_path / "legacy-source", rig.store.repository)
        source.start(first, rig.now)
        source.finish(first.attempt_id, rig.now, "failed", "synthetic_failure")
        old = source.read(first.attempt_id)
        old["identity"]["attempt_id"] = "older-night-format"
        old["brief_and_inputs"].pop("previous_errors")
        with rig.store.connect() as db:
            db.execute(
                "INSERT INTO attempts(id,start,terminal) VALUES (?,?,?)",
                ("older-night-format", encode(old), encode(old)),
            )
    else:
        rig.store.start(first, rig.now)
        rig.store.finish(first.attempt_id, rig.now, "failed", "synthetic_failure")

    retry_at = rig.now + timedelta(days=1)
    repeated = replace(
        first,
        attempt_id="repeated-after-failure",
        mode="night",
        window_start=retry_at,
        window_end=retry_at + timedelta(hours=3),
    )
    rig.store.start(repeated, retry_at)
    with pytest.raises(Stop, match="retry_correction_required"):
        rig.store.reserve(repeated, retry_at)


def test_night_retry__identical_same_night_restart__refused_before_correction(rig):
    first = spec(rig.now, "failed-night")
    first = replace(first, approval=Approval("rung-approval", rig.now, "captain", "rung-binding"))
    rig.store.start(first, rig.now)
    rig.store.reserve(first, rig.now)
    rig.store.finish(first.attempt_id, rig.now, "failed", "synthetic_failure")

    repeated = replace(first, attempt_id="same-night-restart")
    rig.store.start(repeated, rig.now)
    with pytest.raises(Stop, match="night_repeat"):
        rig.store.reserve(repeated, rig.now)


def test_comparison_sample__one_attempt_per_arm_per_task_each_night(rig):
    first = replace(
        spec(rig.now, "sample-first"),
        review=Review(
            "solo",
            builder_requests=60,
            comparison_reviewer_profile_hash="r",
            comparison_reviewer_models=(("reviewer", "sha"),),
        ),
        effective_settings=(("seed", "101"),),
    )
    rig.store.start(first, rig.now)
    rig.store.reserve(first, rig.now)
    rig.store.finish(first.attempt_id, rig.now, "failed", "synthetic_failure")

    same_night = replace(first, attempt_id="sample-same-night", effective_settings=(("seed", "202"),))
    rig.store.start(same_night, rig.now)
    with pytest.raises(Stop, match="comparison_attempt_used"):
        rig.store.reserve(same_night, rig.now)

    next_night_at = rig.now + timedelta(days=1)
    next_night = replace(
        same_night,
        attempt_id="sample-next-night",
        window_start=next_night_at,
        window_end=next_night_at + timedelta(hours=3),
    )
    rig.store.start(next_night, next_night_at)
    assert rig.store.reserve(next_night, next_night_at) == "solo"


def test_comparison_sample__requires_distinct_seeds_for_paired_arms(rig):
    solo = replace(
        comparison_spec(rig.now, "seed-solo", "solo", (("reviewer", "sha"),)),
        mode="night",
        effective_settings=(("seed", "71"),),
    )
    rig.store.start(solo, rig.now)
    assert rig.store.reserve(solo, rig.now) == "solo"
    rig.store.finish(solo.attempt_id, rig.now, "passed", "synthetic_result")

    other_solo = replace(
        comparison_spec(rig.now, "seed-other-solo", "solo", (("other-reviewer", "sha"),)),
        mode="night",
        effective_settings=(("seed", "71"),),
    )
    rig.store.start(other_solo, rig.now)
    with pytest.raises(Stop, match="comparison_seed_reused"):
        rig.store.reserve(other_solo, rig.now)


def test_comparison_sample__full_first_seed_reuse_rejected_after_feedback_change(rig, monkeypatch):
    full = replace(
        comparison_spec(rig.now, "full-first", "full", (("reviewer", "sha"),)),
        mode="night",
        effective_settings=(("seed", "71"),),
    )
    rig.store.start(full, rig.now)
    monkeypatch.setattr(
        rig.store,
        "review_mode",
        lambda spec, *args: "full" if spec.review.arm == "full" else "solo",
    )
    assert rig.store.reserve(full, rig.now) == "full"
    assert rig.store.read(full.attempt_id)["review"]["mode"]["mode"] == "full"
    rig.store.finish(full.attempt_id, rig.now, "passed", "synthetic_result")

    solo = replace(
        comparison_spec(rig.now, "solo-after-full", "solo", (("reviewer", "sha"),)),
        mode="night",
        effective_settings=(("seed", "71"),),
        previous_errors=("changed feedback",),
    )
    rig.store.start(solo, rig.now)
    with pytest.raises(Stop, match="comparison_seed_reused"):
        rig.store.reserve(solo, rig.now)


def test_comparison_sample__reservation_persists_mode_before_recovery(rig, monkeypatch):
    full = replace(
        comparison_spec(rig.now, "crashed-full", "full", (("reviewer", "sha"),)),
        mode="night",
        effective_settings=(("seed", "91"),),
    )
    rig.store.start(full, rig.now)
    monkeypatch.setattr(rig.store, "review_mode", lambda *args: "full")
    assert rig.store.reserve(full, rig.now) == "full"
    recovered_records = rig.store.recover(rig.now)
    assert [record["identity"]["attempt_id"] for record in recovered_records] == [full.attempt_id]
    recovered = rig.store.read(full.attempt_id)
    assert recovered["review"]["mode"]["mode"] == "full"

    solo = replace(
        comparison_spec(rig.now, "solo-after-crash", "solo", (("reviewer", "sha"),)),
        mode="night",
        effective_settings=(("seed", "91"),),
        previous_errors=("changed feedback",),
    )
    rig.store.start(solo, rig.now)
    with pytest.raises(Stop, match="comparison_seed_reused"):
        rig.store.reserve(solo, rig.now)


def test_comparison_sample__requires_recorded_seed(rig):
    sample = replace(
        comparison_spec(rig.now, "seed-missing", "solo", (("reviewer", "sha"),)),
        mode="night",
    )
    rig.store.start(sample, rig.now)
    with pytest.raises(Stop, match="comparison_seed_required"):
        rig.store.reserve(sample, rig.now)


def test_comparison_sample__does_not_inherit_ordinary_retry_requirement(rig):
    previous = replace(
        spec(rig.now, "ordinary-failure"),
        mode="day",
        approval=Approval("ordinary-approval", rig.now, "captain", "binding"),
    )
    rig.store.start(previous, rig.now)
    rig.store.finish(previous.attempt_id, rig.now, "failed", "synthetic_failure")

    sample_at = rig.now + timedelta(days=1)
    sample = replace(
        comparison_spec(sample_at, "fresh-sample", "solo", (("reviewer", "sha"),)),
        mode="night",
        window_start=sample_at,
        window_end=sample_at + timedelta(hours=3),
        effective_settings=(("seed", "81"),),
    )
    rig.store.start(sample, sample_at)
    assert rig.store.reserve(sample, sample_at) == "solo"


def test_night_slots__three_corrected_attempts__fourth_refused(rig):
    """D12: about three sequential attempts per night; a fourth is refused."""
    base = replace(
        spec(rig.now),
        admission_reference="nightshift-build-only:fake-tenant",
        approval=Approval("rung-approval", rig.now, "captain", "rung-binding"),
    )
    for n in range(1, 5):
        attempt = replace(base, attempt_id=f"night-{n}", previous_errors=(f"correction {n}",))
        rig.store.start(attempt, rig.now)
        if n == 4:
            with pytest.raises(Stop, match="night_used"):
                rig.store.reserve(attempt, rig.now)
        else:
            rig.store.reserve(attempt, rig.now)
            rig.store.finish(attempt.attempt_id, rig.now, "passed", "code_checks_passed")
    next_night = rig.now + timedelta(days=1)
    later = replace(base, attempt_id="next-night", previous_errors=("correction 5",))
    rig.store.start(later, next_night)
    rig.store.reserve(later, next_night)


def test_night_slots__legacy_reservation_counts_toward_limit(rig):
    legacy = spec(rig.now, "legacy-night-attempt")
    rig.store.start(legacy, rig.now)
    with rig.store.connect() as db:
        db.execute(
            "INSERT INTO reservations VALUES (?,?)",
            (f"night:{night_key(rig.now)}", legacy.attempt_id),
        )
    rig.store.finish(legacy.attempt_id, rig.now, "passed", "code_checks_passed")

    for n in range(2, 5):
        attempt = replace(
            legacy,
            attempt_id=f"after-legacy-{n}",
            previous_errors=(f"correction {n}",),
        )
        rig.store.start(attempt, rig.now)
        if n == 4:
            with pytest.raises(Stop, match="night_used"):
                rig.store.reserve(attempt, rig.now)
        else:
            rig.store.reserve(attempt, rig.now)
            rig.store.finish(attempt.attempt_id, rig.now, "passed", "code_checks_passed")


def test_night_slots__p5_live_attempt_is_single_use(rig):
    live = replace(spec(rig.now), admission_reference="nightshift-build-only:2026-11-08:binding")
    rig.store.start(live, rig.now)
    rig.store.reserve(live, rig.now, transport_mode="hermes-night-live")
    rig.store.event(
        live.attempt_id,
        "network_policy",
        {"mode": "hermes-night-live", "builder_peak_gib": 30},
    )
    rig.store.finish(live.attempt_id, rig.now, "failed", "synthetic_failure")
    later = replace(live, attempt_id="p5-second", previous_errors=("corrected",))
    rig.store.start(later, rig.now)
    with pytest.raises(Stop, match="night_used"):
        rig.store.reserve(later, rig.now, transport_mode="hermes-night-live")


def test_night_slots__fake_attempt_does_not_consume_p5_live_slot(rig):
    fake = replace(
        spec(rig.now, "fake-before-live"),
        brief="fake attempt before live",
        admission_reference="nightshift-build-only:fake-tenant",
    )
    rig.store.start(fake, rig.now)
    rig.store.reserve(fake, rig.now)
    rig.store.finish(fake.attempt_id, rig.now, "passed", "code_checks_passed")

    live = replace(spec(rig.now, "live-after-fake"), admission_reference="nightshift-build-only:live")
    rig.store.start(live, rig.now)
    rig.store.reserve(live, rig.now, transport_mode="hermes-night-live")


@pytest.mark.parametrize(
    "mode", ["hermes-night-live", "ollama-calibration-night-live"]
)
def test_recovery__abandoned_live_request_requires_release_proof(rig, mode):
    attempt = replace(spec(rig.now), attempt_id="abandoned-live")
    with rig.store.claim(attempt.attempt_id):
        rig.store.start(attempt, rig.now)
        rig.store.event(
            attempt.attempt_id,
            "network_policy",
            {"mode": mode, "builder_peak_gib": 30},
        )
        rig.store.event(attempt.attempt_id, "request", {"id": "abandoned-live:1"})
    result = rig.store.recover(rig.now + timedelta(seconds=1))
    assert result[0]["outcome"]["kind"] == "upstream_release_unproven"
    retry = replace(attempt, attempt_id="after-abandoned-live")
    with pytest.raises(Stop, match="upstream_release_unproven"):
        rig.store.reserve_request(retry, rig.now, "must remain fenced")


def test_comparison_sample__captain_aborts_do_not_complete_sample(rig, monkeypatch):
    reviewers = (
        (("qwen3.6:35b", "digest-35b"),),
        (("qwen3.8:27b-dflash2-nvfp4-64k", "digest-dflash2"),),
    )
    attempt_no = 0
    for arm, reviewer, statuses in (
        ("full", reviewers[0], ("failed",) * 3 + ("operational_abort",) * 7),
        ("full", reviewers[1], ("passed",) * 10),
        ("solo", reviewers[0], ("passed",) * 10),
        ("solo", reviewers[1], ("passed",) * 10),
    ):
        for status in statuses:
            attempt_no += 1
            value = comparison_spec(rig.now, f"sample-{attempt_no}", arm, reviewer)
            add_comparison_record(rig.store, value, rig.now, status)

    current = comparison_spec(rig.now, "sample-current", "full", reviewers[0])
    rig.store.start(current, rig.now)
    monkeypatch.setattr(rig.store, "review_mode", lambda *args: "full")
    assert rig.store.reserve(current, rig.now, "comparison-checker") == "full"


@pytest.mark.parametrize(
    "change",
    [{"profile_hash": "new-builder-profile"}, {"skill_hashes": (("skill", "new-digest"),)}],
)
def test_comparison_sample__completed_old_failures_pause_new_cohort(rig, monkeypatch, change):
    reviewers = (
        (("qwen3.6:35b", "digest-35b"),),
        (("qwen3.8:27b-dflash2-nvfp4-64k", "digest-dflash2"),),
    )
    attempt_no = 0
    for arm, reviewer, statuses in (
        ("full", reviewers[0], ("failed",) * 3 + ("passed",) * 7),
        ("full", reviewers[1], ("passed",) * 10),
        ("solo", reviewers[0], ("passed",) * 10),
        ("solo", reviewers[1], ("passed",) * 10),
    ):
        for status in statuses:
            attempt_no += 1
            value = comparison_spec(rig.now, f"old-cohort-{attempt_no}", arm, reviewer)
            add_comparison_record(rig.store, value, rig.now, status)

    current = replace(comparison_spec(rig.now, "new-cohort", "full", reviewers[0]), **change)
    rig.store.start(current, rig.now)
    monkeypatch.setattr(rig.store, "review_mode", lambda *args: "solo_fallback")
    with pytest.raises(Stop, match="rung_paused"):
        rig.store.reserve(current, rig.now, "comparison-checker")


@pytest.mark.parametrize(
    "reviewer,profile",
    [
        (("qwen3.6:35b", "new-digest"), "reviewer-profile"),
        (("qwen3.6:35b", "digest-35b"), "new-reviewer-profile"),
    ],
)
def test_comparison_sample__retired_reviewer_identity_does_not_pause_new_cohort(
    rig, monkeypatch, reviewer, profile
):
    reviewers = (
        (("qwen3.6:35b", "digest-35b"),),
        (("qwen3.8:27b-dflash2-nvfp4-64k", "digest-dflash2"),),
    )
    attempt_no = 0
    for arm, old_reviewer, statuses in (
        ("full", reviewers[0], ("failed",) * 3 + ("passed",) * 7),
        ("full", reviewers[1], ("passed",) * 10),
        ("solo", reviewers[0], ("passed",) * 10),
        ("solo", reviewers[1], ("passed",) * 10),
    ):
        for status in statuses:
            attempt_no += 1
            value = comparison_spec(rig.now, f"retired-{attempt_no}", arm, old_reviewer)
            add_comparison_record(rig.store, value, rig.now, status)

    current_reviewer = ((reviewer[0], reviewer[1]),)
    current = comparison_spec(rig.now, "current-reviewer", "full", current_reviewer, profile)
    rig.store.start(current, rig.now)
    monkeypatch.setattr(rig.store, "review_mode", lambda *args: "full")
    assert rig.store.reserve(current, rig.now, "comparison-checker") == "full"


@pytest.mark.parametrize(
    "retired_reviewer,retired_profile",
    [
        (("qwen3.8:27b-dflash2-nvfp4-64k", "retired-digest"), "reviewer-profile"),
        (("qwen3.6:35b", "digest-35b"), "retired-profile"),
    ],
)
def test_comparison_sample__retired_partial_identity_does_not_delay_pause(
    rig, monkeypatch, retired_reviewer, retired_profile
):
    current_reviewer = (("qwen3.6:35b", "digest-35b"),)
    attempt_no = 0
    for arm, statuses in (
        ("full", ("failed",) * 3 + ("passed",) * 7),
        ("solo", ("passed",) * 10),
    ):
        for status in statuses:
            attempt_no += 1
            value = comparison_spec(rig.now, f"current-{attempt_no}", arm, current_reviewer)
            add_comparison_record(rig.store, value, rig.now, status)
    for arm in ("full", "solo"):
        value = comparison_spec(rig.now, f"retired-partial-{arm}", arm, (retired_reviewer,), retired_profile)
        add_comparison_record(rig.store, value, rig.now, "passed")

    current = comparison_spec(rig.now, "current-paused", "full", current_reviewer)
    rig.store.start(current, rig.now)
    monkeypatch.setattr(rig.store, "review_mode", lambda *args: "full")
    with pytest.raises(Stop, match="rung_paused"):
        rig.store.reserve(current, rig.now, "comparison-checker")


def test_legacy_request_fingerprint__same_night_repeat__refused(rig):
    prompt = "legacy builder prompt"
    legacy = spec(rig.now, "legacy-request")
    rig.store.start(legacy, rig.now)
    with rig.store.connect() as db:
        db.execute(
            "INSERT INTO reservations VALUES (?,?)",
            ("request:" + digest([night_key(rig.now), prompt]), legacy.attempt_id),
        )
    rig.store.finish(legacy.attempt_id, rig.now, "passed", "code_checks_passed")

    repeated = replace(legacy, attempt_id="repeated-request")
    rig.store.start(repeated, rig.now)
    with pytest.raises(Stop, match="duplicate_request"):
        rig.store.reserve_request(repeated, rig.now, prompt)


def test_night_slots__supervised_attempt_running__second_refused(rig):
    """Several nightly attempts never overlap: a live supervisor lock refuses."""
    first = spec(rig.now, "running")
    rig.store.start(first, rig.now)
    second = replace(first, attempt_id="concurrent", previous_errors=("other",))
    rig.store.start(second, rig.now)
    with rig.store.claim(first.attempt_id):
        with pytest.raises(Stop, match="attempt_active"):
            rig.store.reserve(second, rig.now)
    rig.store.reserve(second, rig.now)


def test_night_retry__changed_feedback__reuses_rung_approval(rig):
    first = spec(rig.now, "failed-night")
    first = replace(first, approval=Approval("rung-approval", rig.now, "captain", "rung-binding"))
    rig.store.start(first, rig.now)
    rig.store.finish(first.attempt_id, rig.now, "failed", "synthetic_failure")

    retry_at = rig.now + timedelta(days=1)
    corrected = replace(
        first,
        attempt_id="corrected-night",
        window_start=retry_at,
        window_end=retry_at + timedelta(hours=3),
        previous_errors=("correct the failing parser boundary",),
    )
    rig.store.start(corrected, retry_at)
    rig.store.reserve(corrected, retry_at)
    assert corrected.approval.binding == first.approval.binding


@pytest.mark.parametrize(
    "change",
    [
        {"brief": "changed"},
        {"profile_hash": "changed"},
        {"models": (("fake", "changed"),)},
        {"limits": Limits(requests=1)},
        {"window_end": None},
        {"shelf_manifest": (("lib", "changed"),)},
        {"skill_hashes": (("skill", "changed"),)},
    ],
)
def test_approval_binding__covered_input_changes__old_approval_cannot_match(rig, change):
    original = spec(rig.now)
    if "window_end" in change:
        change["window_end"] = original.window_end + timedelta(seconds=1)
    assert replace(original, **change).binding() != original.binding()


def test_records__public_existing_directory__refuses_without_changing_permissions(tmp_path):
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    before = public.stat().st_mode
    with pytest.raises(ValueError, match="private"):
        Records(public, tmp_path / "repo")
    assert public.stat().st_mode == before
