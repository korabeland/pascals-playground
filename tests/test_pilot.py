"""Diagnostician pilot arms, swap rule, night rules and scoring, with fakes only.

No model is loaded or called. Each test names the broken behaviour it catches.
"""

import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from playground.contracts import Approval, Limits, Review, Spec, digest
from playground.fakes import FakeClock, FakeFileChecker, FakeGateway, FakeHost, FakeSwap, FakeTools
from playground.gates import EASTERN, Stop
from playground.records import Records
from playground.review import ModelTurn, ReviewLoop
from playground.runner import Services, run_attempt
from playground.scoring import SWAP_FIELDS, score, task_identity

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 4, 15, tzinfo=timezone.utc)
BUILDER = (("qwen3.8:27b-dflash2-nvfp4-64k", "digest-27b"),)
NINE_B = (("qwen3.5:9b-nvfp4-64k", "digest-9b"),)
PAGE = {"index.html": "<html></html>", "style.css": "body{}", "scene.js": "draw()"}
RULES = {
    "C1.files": lambda files: all(name in files for name in PAGE),
    "C5.visible": lambda files: "draw()" in files.get("scene.js", ""),
    "C6.mouse": lambda files: "pointer" in files.get("scene.js", ""),
}
COACH = "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Add a pointer handler that moves the scene.\n"
REPAIR = {"single": 0, "solo": 1, "full": 1}


def events(record, kind):
    return [e["data"] for e in record["log"] if e["kind"] == kind]


def prompts(record, role):
    return [e["prompt"] for e in events(record, "request") if e.get("role") == role]


def write(files):
    return json.dumps({"write": files})


def stubborn(prompt, images):
    """Never adds the pointer: the first draft and every repair fail C6."""
    return write(PAGE)


def learns_from_note(prompt, images):
    files = dict(PAGE)
    if "Next step: Add a pointer" in prompt:
        files["scene.js"] = "draw() pointer"
    return write(files)


def learns_from_failures(prompt, images):
    files = dict(PAGE)
    if "failed checks: C6.mouse" in prompt:
        files["scene.js"] = "draw() pointer"
    return write(files)


def coach(prompt, images):
    return COACH


def pilot_review(arm, **changes):
    full = arm == "full"
    config = Review(
        arm,
        builder_requests=4 * (REPAIR[arm] + 1),
        reviewer_requests=1 if full else 0,
        reviewer_profile_hash="reviewer-9b" if full else None,
        reviewer_models=NINE_B if full else (),
        comparison_reviewer_models=() if full else NINE_B,
        comparison_reviewer_profile_hash=None if full else "reviewer-9b",
        repair_rounds=REPAIR[arm],
    )
    return replace(config, **changes)


@pytest.fixture
def pilot_rig(tmp_path):
    store = Records(tmp_path / "private-records", REPO)

    def run(
        *,
        arm="full",
        builder=learns_from_note,
        reviewer=coach,
        swap=None,
        screenshots=(),
        reviewer_modes=("instant",),
        limits=None,
        attempt_id="pilot-1",
        seed=None,
    ):
        spec = Spec(
            attempt_id,
            "day",
            0,
            "pilot fixture",
            "approved synthetic brief: a page that answers the mouse",
            "fake-profile",
            "config-27b",
            BUILDER,
            NOW,
            NOW + timedelta(hours=3),
            limits or Limits(requests=9, tool_calls=200, reply_tokens=4096, elapsed_seconds=1200),
            effective_settings=(("seed", seed or attempt_id + "-seed"),),
            review=pilot_review(arm),
        )
        spec = replace(spec, approval=Approval("approve-" + attempt_id, NOW, "captain", spec.binding()))
        clock = FakeClock(NOW)
        tools = FakeTools(clock)
        custom_swap = swap is not None
        fake_swap = swap(clock) if custom_swap else FakeSwap(clock)
        bound_builder = (lambda p, i: builder(p, i, fake_swap)) if custom_swap else builder
        bound_reviewer = (lambda p, i: reviewer(p, i, fake_swap)) if custom_swap else reviewer
        services = Services(
            clock,
            FakeHost(clock),
            FakeGateway(clock, spec.profile_hash, spec.models, respond=bound_builder),
            tools,
            FakeFileChecker(tools, RULES, screenshots=screenshots),
            reviewer=FakeGateway(clock, "reviewer-9b", NINE_B, reviewer_modes, respond=bound_reviewer)
            if arm == "full"
            else None,
            swap=fake_swap,
        )
        return run_attempt(spec, ReviewLoop(), services, store)

    run.store = store
    return run


def test_pilot_single__first_draft_checked_once__no_repair_round(pilot_rig):
    """Catches: a single arm that keeps repairing, or consults anyone after its draft."""
    record = pilot_rig(arm="single", builder=stubborn)
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["kind"] == "round_limit"
    assert [r["failed"] for r in record["review"]["rounds"]] == [["C6.mouse"]]
    assert len(prompts(record, "builder")) == 1
    assert prompts(record, "reviewer") == []
    assert record["review"]["mode"] == {"mode": "pilot"}


def test_pilot_single__passing_first_draft__passes(pilot_rig):
    record = pilot_rig(arm="single", builder=lambda p, i: write(dict(PAGE, **{"scene.js": "draw() pointer"})))
    assert record["outcome"]["status"] == "passed"
    assert len(record["review"]["rounds"]) == 1


def test_pilot_builder_prompts__different_seeds_reach_the_first_request(pilot_rig):
    first = pilot_rig(attempt_id="seed-one", seed="one")
    second = pilot_rig(attempt_id="seed-two", seed="two")
    first_prompt = prompts(first, "builder")[0]
    second_prompt = prompts(second, "builder")[0]
    assert "Attempt seed: one" in first_prompt
    assert "Attempt seed: two" in second_prompt
    assert first_prompt != second_prompt


def test_pilot_solo__one_repair_round_from_raw_checker_report(pilot_rig):
    """Catches: solo repairs that never see the checker report, or a reviewer in solo."""
    record = pilot_rig(arm="solo", builder=learns_from_failures)
    assert record["outcome"]["status"] == "passed"
    assert [r["failed"] for r in record["review"]["rounds"]] == [["C6.mouse"], []]
    second = prompts(record, "builder")[1]
    assert "## Latest checker failures" in second and "failed checks: C6.mouse" in second
    assert prompts(record, "reviewer") == []


def test_pilot_solo__failed_repair__stops_after_exactly_one_repair_round(pilot_rig):
    """Catches: the open-ended loop running a third round inside a pilot arm."""
    record = pilot_rig(arm="solo", builder=stubborn)
    assert record["outcome"]["kind"] == "round_limit"
    assert len(record["review"]["rounds"]) == 2
    assert record["review"]["stop"] == {"round": 2, "reason": "round_limit"}


def test_pilot_full__uncalibrated_9b_note_reaches_builder_without_screenshots(pilot_rig):
    """Catches: the uncalibrated reviewer silently falling back to solo, or seeing screenshots."""
    shots = [{"source": "page", "seed": 1, "sha256": "a" * 64, "path": "shot-1.png"}]
    record = pilot_rig(arm="full", screenshots=shots)
    assert not pilot_rig.store.calibration_signoffs()
    assert record["outcome"]["status"] == "passed"
    rounds = record["review"]["rounds"]
    assert rounds[0]["reviewer"]["status"] == "accepted"
    assert rounds[0]["reviewer"]["screenshots"] == {"given": 0, "trusted": False}
    assert all("images" not in e for e in events(record, "request"))
    assert "Next step: Add a pointer handler" in prompts(record, "builder")[1]
    assert rounds[1]["after_reviewer_note"] is True
    assert len(prompts(record, "reviewer")) == 1  # No note after the last round.


def turn_aware_builder(prompt, images, swap):
    if "builder" not in swap.resident:
        return "builder ran while unloaded"
    return learns_from_note(prompt, images)


def turn_aware_reviewer(prompt, images, swap):
    if "builder" in swap.resident:
        return "DIAGNOSIS: both models were loaded.\nNEXT STEP: Stop here.\n"
    return COACH


def test_pilot_full__builder_leaves_before_reviewer_and_returns_for_repair(pilot_rig):
    """Catches: a reviewer request while the builder is loaded, or a repair before reload."""
    record = pilot_rig(
        arm="full",
        builder=turn_aware_builder,
        reviewer=turn_aware_reviewer,
        swap=lambda clock: FakeSwap(
            clock,
            seconds={"release_builder": 3, "confirm_reviewer_released": 1, "reload_builder": 7},
        ),
    )
    assert record["outcome"]["status"] == "passed"
    first = record["review"]["rounds"][0]
    assert first["reviewer"]["note"]["diagnosis"] == "The page ignores the mouse."
    assert first["swap"] == {
        "round": 1,
        "status": "restored",
        "builder_resident_before_unload": True,
        "builder_unload_seconds": 3,
        "reviewer_unload_seconds": 1,
        "builder_reload_seconds": 7,
        "total_seconds": first["swap"]["total_seconds"],
    }
    assert "swap" not in record["review"]["rounds"][1]


def test_pilot_full__unconfirmed_builder_unload__setup_failure_without_reviewer_request(pilot_rig):
    """Catches: loading the reviewer while the builder may still be loaded."""
    record = pilot_rig(
        arm="full",
        builder=turn_aware_builder,
        reviewer=turn_aware_reviewer,
        swap=lambda clock: FakeSwap(clock, fail="release_builder"),
    )
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["kind"] == "builder_unload_unconfirmed"
    assert prompts(record, "reviewer") == []
    assert len(prompts(record, "builder")) == 1
    assert record["review"]["rounds"][0]["swap"]["status"] == "builder_unload_unconfirmed"


def test_pilot_full__unconfirmed_reviewer_unload__builder_never_reloaded(pilot_rig):
    """Catches: reloading the builder while the reviewer may still be loaded."""
    record = pilot_rig(
        arm="full",
        builder=turn_aware_builder,
        reviewer=turn_aware_reviewer,
        swap=lambda clock: FakeSwap(clock, fail="confirm_reviewer_released"),
    )
    assert record["outcome"]["status"] == "setup_failure"
    assert record["outcome"]["kind"] == "reviewer_unload_unconfirmed"
    swap = record["review"]["rounds"][0]["swap"]
    assert swap["status"] == "reviewer_unload_unconfirmed"
    assert "builder_reload_seconds" not in swap
    assert len(prompts(record, "builder")) == 1


def test_pilot_full__reviewer_timeout__still_confirms_release_and_reloads(pilot_rig):
    """Catches: a soft reviewer problem skipping the reload, so the repair round breaks."""
    record = pilot_rig(
        arm="full",
        builder=lambda p, i, swap: learns_from_failures(p, i) if "builder" in swap.resident else "x",
        reviewer=turn_aware_reviewer,
        reviewer_modes=("stall",),
        swap=lambda clock: FakeSwap(clock),
    )
    first = record["review"]["rounds"][0]
    assert first["reviewer"]["status"] == "request_timeout"
    assert first["swap"]["status"] == "restored"
    assert "builder_reload_seconds" in first["swap"]
    assert record["outcome"]["status"] == "passed"


@pytest.mark.parametrize("stop_at", ["guard", "reload"])
def test_model_turn__confirmed_unload_is_emitted_before_later_stop(stop_at):
    events = []
    calls = []
    clock = FakeClock(NOW)

    class Swap:
        def confirm_reviewer_released(self, budget):
            calls.append("confirm")
            return {"reviewer_unload_seconds": 1.0}

        def reload_builder(self, budget):
            calls.append("reload")
            if stop_at == "reload":
                raise Stop("builder_reload_failed", "setup_failure")
            return {"builder_reload_seconds": 2.0}

    class Guard:
        started = 0

        def check(self, **_):
            if stop_at == "guard":
                raise Stop("protected_job", "operational_abort")

    attempt = SimpleNamespace(
        services=SimpleNamespace(clock=clock),
        guard=Guard(),
        spec=SimpleNamespace(limits=SimpleNamespace(elapsed_seconds=60)),
        emit=lambda kind, data: events.append((kind, data)),
    )
    turn = ModelTurn(attempt, Swap(), 1)
    with pytest.raises(Stop):
        turn.restore()
    assert calls[0] == "confirm"
    assert events[0][0] == "review_swap"
    assert events[0][1]["reviewer_unload_seconds"] == 1.0
    assert ("reload" in calls) is (stop_at == "reload")


def test_pilot_full__swap_seconds_count_against_the_shared_limit(pilot_rig):
    """Catches: reload time charged outside the full arm's time budget."""
    record = pilot_rig(
        arm="full",
        builder=turn_aware_builder,
        reviewer=turn_aware_reviewer,
        swap=lambda clock: FakeSwap(clock, seconds={"reload_builder": 1300}),
    )
    assert record["outcome"]["kind"] == "elapsed_limit"
    assert len(prompts(record, "builder")) == 1


def test_pilot_full__swap_without_pilot_review__refused(tmp_path):
    """Catches: a model swap slipped into a non-pilot attempt."""
    store = Records(tmp_path / "other", REPO)
    spec = Spec(
        "plain",
        "day",
        1,
        "fixture",
        "brief",
        "fake",
        "hash",
        BUILDER,
        NOW,
        NOW + timedelta(hours=1),
    )
    spec = replace(spec, approval=Approval("approve-plain", NOW, "captain", spec.binding()))
    clock = FakeClock(NOW)
    services = Services(
        clock,
        FakeHost(clock),
        FakeGateway(clock, "hash", BUILDER),
        FakeTools(clock),
        FakeFileChecker(FakeTools(clock), RULES),
        swap=object(),
    )
    record = run_attempt(spec, [], services, store)
    assert record["outcome"]["kind"] == "model_swap_forbidden"


@pytest.mark.parametrize(
    "arm, rounds, message",
    [
        ("single", 1, "single arm is exactly one round"),
        ("solo", 0, "single arm is exactly one round"),
        ("calibration", 1, "calibration has no repair rounds"),
    ],
)
def test_review_contract__pilot_round_shapes__enforced(arm, rounds, message):
    """Catches: a pilot arm whose round count differs from its name."""
    review = Review(
        arm,
        builder_requests=0 if arm == "calibration" else 4,
        reviewer_requests=1 if arm == "calibration" else 0,
        reviewer_profile_hash="r" if arm == "calibration" else None,
        reviewer_models=NINE_B if arm == "calibration" else (),
        comparison_reviewer_models=() if arm == "calibration" else NINE_B,
        comparison_reviewer_profile_hash=None if arm == "calibration" else "r",
        repair_rounds=rounds,
    )
    with pytest.raises(ValueError, match=message):
        review.validate(Limits(), 0)


def test_review_contract__open_ended_review_binding_unchanged():
    """Catches: the new field silently changing every earlier P4R approval binding."""
    spec = Spec(
        "a",
        "day",
        1,
        "t",
        "b",
        "p",
        "h",
        BUILDER,
        NOW,
        NOW + timedelta(hours=1),
        review=Review("full", reviewer_profile_hash="r", reviewer_models=NINE_B),
    )
    values = asdict(spec)
    for key in ("attempt_id", "parent_attempt", "approval", "admission_reference"):
        values.pop(key)
    values["review"].pop("repair_rounds")
    values["window_start"] = spec.window_start.isoformat()
    values["window_end"] = spec.window_end.isoformat()
    assert spec.binding() == digest(values)
    assert replace(spec, review=replace(spec.review, repair_rounds=1)).binding() != spec.binding()


# Night rules -------------------------------------------------------------------------------------

NIGHT = datetime(2026, 11, 5, 23, tzinfo=EASTERN)


def night_spec(attempt_id, *, arm="single", brief="task A", seed=None, pilot=True):
    review = pilot_review(arm) if pilot else None
    spec = Spec(
        attempt_id,
        "night",
        0,
        "pilot",
        brief,
        "playground",
        "config-27b",
        BUILDER,
        NIGHT,
        NIGHT + timedelta(hours=7),
        Limits(requests=9, elapsed_seconds=2400, request_seconds=900),
        admission_reference="nightshift-diagnostician-pilot:fixture",
        effective_settings=(("seed", seed or attempt_id + "-seed"),) if seed != "" else (),
        review=review,
    )
    return spec


def reserve(store, spec, mode):
    store.start(spec, NIGHT)
    store.event(spec.attempt_id, "network_policy", {"mode": mode, "builder_peak_gib": 30})
    try:
        return store.reserve(spec, NIGHT, "checker-v1", transport_mode=mode)
    finally:
        store.finish(spec.attempt_id, NIGHT, "failed", "round_limit")


def test_night__three_pilot_arms_of_one_task__admitted_then_night_full(tmp_path):
    """Catches: the one-P5-attempt rule refusing the second pilot arm, or a fourth attempt."""
    store = Records(tmp_path / "records", REPO)
    modes = [
        reserve(store, night_spec(f"arm-{arm}", arm=arm), "pilot-night-live")
        for arm in ("single", "solo", "full")
    ]
    assert modes == ["pilot", "pilot", "pilot"]
    with pytest.raises(Stop, match="night_used"):
        reserve(store, night_spec("arm-single-again", arm="single", seed="other"), "pilot-night-live")


def test_night__pilot_arm_repeated_for_same_task__refused(tmp_path):
    """Catches: a second sample of one arm on one task in one night."""
    store = Records(tmp_path / "records", REPO)
    reserve(store, night_spec("first", arm="solo"), "pilot-night-live")
    with pytest.raises(Stop, match="comparison_attempt_used"):
        reserve(store, night_spec("second", arm="solo", seed="new-seed"), "pilot-night-live")


def test_night__pilot_arm_without_seed__refused(tmp_path):
    """Catches: paired arms opening with one indistinguishable builder request."""
    store = Records(tmp_path / "records", REPO)
    with pytest.raises(Stop, match="comparison_seed_required"):
        reserve(store, night_spec("no-seed", seed=""), "pilot-night-live")


def test_night__second_pilot_task__refused(tmp_path):
    """Catches: two tasks' arms spending more than one night's live builder budget."""
    store = Records(tmp_path / "records", REPO)
    reserve(store, night_spec("task-a", arm="single"), "pilot-night-live")
    with pytest.raises(Stop, match="night_used"):
        reserve(store, night_spec("task-b", arm="solo", brief="task B"), "pilot-night-live")


def test_night__pilot_and_p5_never_share_a_night(tmp_path):
    """Catches: a P5 attempt after pilot arms, or pilot arms after a P5 attempt."""
    store = Records(tmp_path / "records", REPO)
    reserve(store, night_spec("pilot", arm="single"), "pilot-night-live")
    with pytest.raises(Stop, match="night_used"):
        reserve(store, night_spec("p5", brief="p5 task", pilot=False), "hermes-night-live")
    other = Records(tmp_path / "other", REPO)
    reserve(other, night_spec("p5", brief="p5 task", pilot=False), "hermes-night-live")
    with pytest.raises(Stop, match="night_used"):
        reserve(other, night_spec("pilot", arm="single"), "pilot-night-live")


# Scoring -----------------------------------------------------------------------------------------


def pilot_record(n, arm, rounds, status="failed", *, seconds=600, task="task A", mode="pilot", swap=None):
    entries = [{"round": i + 1, "failed": failed, "broke": broke} for i, (failed, broke) in enumerate(rounds)]
    if swap and entries:
        entries[0]["swap"] = swap
    full = arm == "full"
    return {
        "identity": {"attempt_id": f"{arm}-{n}", "rung": 0},
        "model_and_profile": {"models": BUILDER, "configuration_hash": "config-27b"},
        "review": {
            "arm": arm,
            "mode": {"mode": mode},
            "reviewer_models": NINE_B if full else (),
            "reviewer_profile_hash": "reviewer-9b" if full else None,
            "comparison_reviewer_models": () if full else NINE_B,
            "comparison_reviewer_profile_hash": None if full else "reviewer-9b",
            "rounds": entries,
        },
        "brief_and_inputs": {"task_identity": task_identity(task, None), "skill_hashes": []},
        "checker": {"version": "checker-v1"},
        "outcome": {"status": status, "kind": "fixture"},
        "resources": {"elapsed_seconds": seconds},
    }


FAIL, PASS = (["C6.mouse"], []), ([], [])


def test_scoring__pilot_first_repair_pass_rate_per_arm():
    """Catches: first-draft passes counted as repairs, or aborts inside the rate."""
    records = [
        pilot_record(1, "single", [PASS], "passed", seconds=300),
        *(pilot_record(n, "single", [FAIL], seconds=300) for n in (2, 3, 4)),
        pilot_record(1, "solo", [PASS], "passed", task="task B"),
        pilot_record(2, "solo", [FAIL, PASS], "passed"),
        pilot_record(3, "solo", [FAIL, FAIL]),
        pilot_record(4, "solo", [FAIL, FAIL]),
        pilot_record(
            1,
            "full",
            [FAIL, PASS],
            "passed",
            swap={"builder_unload_seconds": 4, "builder_reload_seconds": 30},
        ),
        pilot_record(2, "full", [FAIL, PASS], "passed"),
        pilot_record(3, "full", [FAIL, (["C6.mouse", "C5.visible"], ["C5.visible"])]),
        pilot_record(4, "full", [FAIL], "setup_failure"),
        pilot_record(5, "full", [], "failed"),
    ]
    (group,) = score(records)["pilot"]
    assert group["measure"] == "first_repair_pass_rate"
    assert group["reviewer_models"] == NINE_B
    single, solo, full = (group["arms"][arm] for arm in ("single", "solo", "full"))
    assert (single["first_draft_passes"], single["repair_attempts"], single["first_repair_passes"]) == (
        1,
        3,
        0,
    )
    assert single["first_repair_pass_rate"] == 0
    assert single["seconds_per_pass"] == 1200
    assert (solo["first_draft_passes"], solo["repair_attempts"], solo["first_repair_passes"]) == (1, 3, 1)
    assert solo["first_repair_pass_rate"] == pytest.approx(1 / 3)
    assert solo["final_passes"] == 2 and solo["tasks"] == 2
    assert (full["repair_attempts"], full["first_repair_passes"]) == (3, 2)
    assert full["first_repair_pass_rate"] == pytest.approx(2 / 3)
    assert full["setup_failures"] == 1 and full["decided"] == 4
    assert full["first_draft_unchecked"] == 1
    assert (full["repair_rounds_with_new_breaks"], full["newly_broken_checks"]) == (1, 1)
    assert full["swap_seconds"] == 34
    assert full["seconds_per_pass"] == 1200


def test_scoring__pilot_swap_seconds_include_residency_checks_once(pilot_rig):
    solo_record = pilot_rig(arm="solo", builder=learns_from_failures, attempt_id="solo-residency")
    full_record = pilot_rig(arm="full", attempt_id="full-residency")
    (group,) = score([solo_record, full_record])["pilot"]

    def residency_seconds(record):
        return sum(
            event["data"]["reviewer_unload_seconds"]
            for event in record["log"]
            if event["kind"] == "reviewer_residency"
        )

    solo = group["arms"]["solo"]
    full = group["arms"]["full"]
    assert residency_seconds(solo_record) > 0
    assert solo["swap_seconds"] == residency_seconds(solo_record)
    full_round_swaps = sum(
        sum((entry.get("swap") or {}).get(name) or 0 for name in SWAP_FIELDS)
        for entry in full_record["review"]["rounds"]
    )
    assert full["swap_seconds"] == pytest.approx(residency_seconds(full_record) + full_round_swaps)


def test_scoring__pilot_and_open_ended_arms_stay_apart():
    """Catches: pilot samples feeding the P4R success bar, or P4R samples in the pilot."""
    records = [
        pilot_record(1, "full", [FAIL, PASS], "passed"),
        pilot_record(2, "full", [FAIL, PASS], "passed", mode="full"),
        pilot_record(3, "solo", [FAIL, PASS], "passed", mode="solo"),
    ]
    result = score(records)
    assert result["pilot"][0]["arms"]["full"]["attempts"] == 1
    assert result["pilot"][0]["arms"]["solo"]["attempts"] == 0
    assert [row["full"]["decided"] for row in result["reviewer_models"]] == [1]
