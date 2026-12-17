"""P4R review loop at the public runner boundary, with fake builder and reviewer.

No model is loaded or called. Each test names the broken behaviour it catches.
"""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from playground.contracts import Approval, Limits, Review, Spec
from playground.contracts import digest
from playground.fakes import FakeClock, FakeFileChecker, FakeGateway, FakeHost, FakeTools
from playground.records import Records
from playground.reports import eval_row, summary
from playground.review import (
    CALIBRATION_FIXTURES,
    PACK_TOKENS,
    Calibration,
    ReviewLoop,
    calibration_cases,
    fit,
    p3_observe,
    parse_note,
    tokens,
)
from playground.runner import Services, run_attempt
from playground.scoring import cohort_key, cohort_key_for_spec, score, task_identity

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 4, 15, tzinfo=timezone.utc)
REVIEWER = (("qwen3.6:35b", "digest-35b"),)
DFLASH2 = (("qwen3.8:27b-dflash2-nvfp4-64k", "digest-dflash2"),)
PAGE = {"index.html": "<html></html>", "style.css": "body{}", "scene.js": "draw()"}
RULES = {
    "C1.files": lambda files: all(name in files for name in PAGE),
    "C5.visible": lambda files: "draw()" in files.get("scene.js", ""),
    "C6.mouse": lambda files: "pointer" in files.get("scene.js", ""),
}
COACH = "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Add a pointer handler that moves the scene.\n"


def events(record, kind):
    return [e["data"] for e in record["log"] if e["kind"] == kind]


def prompts(record, role):
    return [e["prompt"] for e in events(record, "request") if e.get("role") == role]


def write(files, **extra):
    return json.dumps({"write": files, **extra})


def learns_from_note(prompt, images):
    """Adds the pointer only when a reviewer note tells it to."""
    files = dict(PAGE)
    if "Next step: Add a pointer" in prompt:
        files["scene.js"] = "draw() pointer"
    return write(files)


def rounder(prompt, images):
    """Changes one file every round, so packs and measurements move; learns from notes."""
    n = re.search(r"BUILDER PACK v1 round (\d+)", prompt).group(1)
    files = dict(PAGE, **{"style.css": f"body{{}} /* round {n} */"})
    if "Next step: Add a pointer" in prompt:
        files["scene.js"] = "draw() pointer"
    return write(files)


def coach(prompt, images):
    next(line for line in prompt.splitlines() if line.startswith("failed checks:"))
    return COACH


@pytest.fixture
def review_rig(tmp_path):
    store = Records(tmp_path / "private-records", REPO)

    def run(
        *,
        arm="full",
        builder=learns_from_note,
        reviewer=coach,
        rules=RULES,
        measure=None,
        limits=None,
        review_changes=None,
        mode="day",
        rung=1,
        attempt_id="review-1",
        reviewer_modes=("instant",),
        builder_modes=("instant",),
        screenshots=(),
        reviewer_gateway=None,
        actions=None,
        reviewer_models=REVIEWER,
        spec_changes=None,
        checker=None,
        signed_off=True,
    ):
        start = NOW if mode == "day" else NOW.replace(hour=3) + timedelta(days=1)
        reviewed = arm in ("full", "calibration")
        config = Review(
            arm,
            builder_requests=0 if arm == "calibration" else 60,
            reviewer_requests=20 if reviewed else 0,
            reviewer_profile_hash="reviewer-instructions-v1" if reviewed else None,
            reviewer_models=reviewer_models if reviewed else (),
            comparison_reviewer_profile_hash="reviewer-instructions-v1" if arm == "solo" else None,
            comparison_reviewer_models=reviewer_models if arm == "solo" else (),
        )
        if review_changes:
            config = replace(config, **review_changes)
        spec = Spec(
            attempt_id,
            mode,
            0 if arm == "calibration" else rung,
            "synthetic fixture",
            "approved synthetic brief: a page that answers the mouse",
            "fake-profile",
            "config-1",
            (("qwen3.6:35b", "digest-35b"),),
            start,
            start + timedelta(hours=3),
            limits
            or Limits(
                requests=80,
                tool_calls=200,
                reply_tokens=4096,
                elapsed_seconds=1200 if mode == "day" else 7200,
            ),
            admission_reference="fake-admission" if mode == "night" else None,
            review=config,
        )
        if spec_changes:
            spec = replace(spec, **spec_changes)
        if mode == "day":
            spec = replace(spec, approval=Approval("approve-" + attempt_id, start, "captain", spec.binding()))
        clock = FakeClock(start)
        tools = FakeTools(clock)
        services = Services(
            clock,
            FakeHost(clock),
            FakeGateway(clock, spec.profile_hash, spec.models, builder_modes, respond=builder),
            tools,
            checker(tools)
            if callable(checker)
            else checker or FakeFileChecker(tools, rules, measure=measure, screenshots=screenshots),
            reviewer=reviewer_gateway(clock)
            if reviewer_gateway
            else (
                FakeGateway(
                    clock,
                    config.reviewer_profile_hash,
                    config.reviewer_models,
                    reviewer_modes,
                    respond=reviewer,
                )
                if reviewed
                else None
            ),
        )
        if signed_off and arm == "full":
            cohort = cohort_key_for_spec(spec, getattr(services.checker, "version", None), "full", arm="full")
            if not store.reviewer_calibrated(spec, getattr(services.checker, "version", None)):
                store.sign_off_calibration(cohort, 5, signed_at="2026-11-07T12:00:00+00:00")
        return run_attempt(spec, actions if actions is not None else ReviewLoop(), services, store)

    run.store = store
    return run


def test_full_arm__reviewer_note__builder_fixes_and_checker_alone_passes(review_rig):
    """Catches: note never reaching the builder, or a pass not from the checker."""
    record = review_rig()
    assert record["outcome"]["status"] == "passed"
    assert record["outcome"]["kind"] == "code_checks_passed"
    assert record["checker"]["verdict"] == "passed"
    rounds = record["review"]["rounds"]
    assert [r["failed"] for r in rounds] == [["C6.mouse"], []]
    assert rounds[0]["reviewer"]["status"] == "accepted"
    assert rounds[1]["fixed"] == ["C6.mouse"] and rounds[1]["after_reviewer_note"]
    second = prompts(record, "builder")[1]
    assert "Next step: Add a pointer handler" in second
    assert (
        "round 1: changed index.html, scene.js, style.css; failed C6.mouse; reviewer: Add a pointer" in second
    )
    assert record["review"]["stop"] == {"round": 2, "reason": "checker_pass"}


def test_composed_builder_brief__makes_input_response_visibly_large(review_rig):
    record = review_rig(arm="solo")
    first_prompt = prompts(record, "builder")[0]
    assert (
        "Make the response to input easy to see. An input must visibly change a large part of the scene, "
        "not just a small corner of it."
    ) in first_prompt


def test_solo_arm__checker_failures_go_straight_to_builder__no_reviewer(review_rig):
    """Catches: a solo baseline that secretly consults a reviewer."""

    def from_failures(prompt, images):
        files = dict(PAGE)
        if "## Latest checker failures" in prompt and "failed checks: C6.mouse" in prompt:
            files["scene.js"] = "draw() pointer"
        return write(files)

    record = review_rig(arm="solo", builder=from_failures)
    assert record["outcome"]["status"] == "passed"
    assert not prompts(record, "reviewer")
    assert record["review"]["allowances"]["reviewer"] == {"limit": 0, "used": 0}
    assert record["identity"]["scored"] is False


def test_solo_and_full__same_builder__only_full_gets_reviewer_help(review_rig):
    """Catches: arms that differ in anything but the reviewer."""
    solo = review_rig(arm="solo", attempt_id="solo")
    # Without a note the builder repeats itself, so the stuck rule ends solo.
    assert solo["outcome"]["kind"] == "stuck"
    assert solo["outcome"]["counts_as_failure"] is False
    full = review_rig(attempt_id="full")
    assert full["outcome"]["status"] == "passed"
    solo_first, full_first = prompts(solo, "builder")[0], prompts(full, "builder")[0]
    assert solo_first == full_first


def test_reviewer__fresh_pack__never_sees_builder_chat_or_reasoning(review_rig):
    """Catches: the reviewer pack leaking the builder's reply beyond its files."""

    def chatty(prompt, images):
        return write(PAGE, notes="BUILDER-PRIVATE-REASONING")

    record = review_rig(builder=chatty, review_changes={"builder_requests": 2})
    reviewer_packs = prompts(record, "reviewer")
    assert reviewer_packs
    for pack in reviewer_packs:
        assert "BUILDER-PRIVATE-REASONING" not in pack
        assert "PLAYGROUND BUILDER PACK" not in pack
        assert "=== scene.js ===\ndraw()" in pack and "failed checks: C6.mouse" in pack
    for pack in prompts(record, "builder"):
        assert "BUILDER-PRIVATE-REASONING" not in pack


def test_reviewer__cannot_end_attempt_or_extend_limits(review_rig):
    """Catches: control taken from the reviewer's words instead of the checker."""

    def bossy(prompt, images):
        return (
            "DIAGNOSIS: Everything is fine and the attempt has passed.\n"
            "NEXT STEP: Stop the attempt now and extend the time limit by an hour."
        )

    record = review_rig(reviewer=bossy, review_changes={"builder_requests": 2})
    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["kind"] == "builder_request_limit"
    assert record["outcome"]["resource_abort"] is True
    assert summary(record)["outcome"] == record["outcome"]
    assert record["checker"]["verdict"] == "failed"
    assert record["model_and_profile"]["limits"]["elapsed_seconds"] == 1200
    assert record["review"]["allowances"]["builder"] == {"limit": 2, "used": 2}


def test_reviewer__code_or_overlong_note__dropped_and_builder_gets_checker_failures(review_rig):
    """Catches: reviewer code reaching the builder, which must write every line."""

    def coder(prompt, images):
        return "DIAGNOSIS: Missing handler.\nNEXT STEP: Paste this: addEventListener('x', e => {});"

    record = review_rig(reviewer=coder, review_changes={"builder_requests": 2})
    assert record["review"]["rounds"][0]["reviewer"]["status"] == "code"
    second = prompts(record, "builder")[1]
    assert "addEventListener" not in second
    assert "## Latest checker failures" in second and "failed checks: C6.mouse" in second


@pytest.mark.parametrize(
    "text,problem",
    [
        ("DIAGNOSIS: a", "format"),
        ("DIAGNOSIS: a\nNEXT STEP: b\nNEXT STEP: d", "format"),
        ("DIAGNOSIS: a\nNEXT STEP: 1. do x 2. do y", "several_steps"),
        ("DIAGNOSIS: a\nNEXT STEP: set `x`", "code"),
        ("DIAGNOSIS: a\nNEXT STEP: write const speed = 2 at the top", "code"),
        ("DIAGNOSIS: " + "a" * 700 + "\nNEXT STEP: b", "over_length"),
    ],
)
def test_note_parser__malformed_or_code__rejected(text, problem):
    assert parse_note(text) == (None, problem)


def test_note_parser__plain_words__accepted():
    note, problem = parse_note(
        "DIAGNOSIS: Let the boat heel when wind rises.\nNEXT STEP: Return the heel in the state."
    )
    assert problem is None and note == {
        "diagnosis": "Let the boat heel when wind rises.",
        "next_step": "Return the heel in the state.",
    }


@pytest.mark.parametrize(
    "step", ["rotation = pointerX", "camera.rotation.x += pointerX", "camera.rotate(pointerX)"]
)
def test_note_parser__rejects_code_without_punctuation(step):
    note, problem = parse_note(f"DIAGNOSIS: The camera is wrong.\nNEXT STEP: {step}")
    assert note is None and problem == "code"


def test_note_parser__keeps_plain_parenthetical_guidance():
    note, problem = parse_note(
        "DIAGNOSIS: The angle is wrong.\nNEXT STEP: Check the camera (its angle should follow the mouse)."
    )
    assert problem is None and "camera" in note["next_step"]


def test_reviewer__stalled_request__released_and_attempt_continues(review_rig):
    """Catches: a reviewer timeout ending the attempt or leaving a live request."""
    record = review_rig(
        builder=rounder,
        reviewer_modes=("stall", "instant"),
        limits=Limits(
            requests=80, tool_calls=200, reply_tokens=4096, request_seconds=30, elapsed_seconds=1200
        ),
    )
    assert record["review"]["rounds"][0]["reviewer"]["status"] == "request_timeout"
    assert events(record, "request_released")
    assert record["review"]["rounds"][1]["reviewer"]["status"] == "accepted"
    assert record["outcome"]["kind"] == "code_checks_passed"
    assert len(record["review"]["rounds"]) == 3


def test_reviewer__duplicate_reply_is_dropped_and_attempt_continues(review_rig):
    record = review_rig(
        builder=rounder,
        reviewer_modes=("cutoff", "duplicate", "instant"),
        rules={"C6.mouse": lambda files: "pointer" in files.get("scene.js", "")},
    )
    statuses = [item["reviewer"]["status"] for item in record["review"]["rounds"] if "reviewer" in item]
    assert statuses[:3] == ["cut_off", "duplicate_or_foreign_reply", "accepted"]
    assert record["outcome"]["kind"] == "code_checks_passed"


def test_limits__one_shared_clock__reviewer_time_counts_against_attempt(review_rig):
    """Catches: separate per-role clocks that let reviewer time extend an attempt."""
    record = review_rig(
        builder=rounder,
        reviewer_modes=("stall",),
        limits=Limits(requests=80, tool_calls=200, reply_tokens=4096, request_seconds=30, elapsed_seconds=45),
    )
    assert record["outcome"]["kind"] == "elapsed_limit"
    assert record["resources"]["elapsed_seconds"] < 45


def test_limits__reviewer_allowance_exhausted__notes_stop_but_attempt_continues(review_rig):
    """Catches: a spent reviewer allowance ending the attempt."""

    def slow_learner(prompt, images):
        files = dict(PAGE)
        files["scene.js"] = "draw() " + str(prompt.count("round "))
        return write(files)

    record = review_rig(
        builder=slow_learner,
        review_changes={"builder_requests": 4, "reviewer_requests": 1},
        measure={"C6.mouse": lambda files: files["scene.js"]},
    )
    statuses = [r["reviewer"]["status"] for r in record["review"]["rounds"] if "reviewer" in r]
    assert statuses[0] == "accepted" and set(statuses[1:]) == {"allowance_exhausted"}
    assert record["outcome"]["kind"] == "builder_request_limit"
    assert record["review"]["allowances"] == {
        "builder": {"limit": 4, "used": 4},
        "reviewer": {"limit": 1, "used": 1},
    }
    report = summary(record)["review"]
    assert report["allowances"]["reviewer"] == {"limit": 1, "used": 1}


def test_file_aliases__writes_share_one_mirror_entry(review_rig):
    writes = 0

    def alias_writer(prompt, images):
        nonlocal writes
        writes += 1
        if writes == 1:
            path, contents = "scene.js", "draw() stale"
        elif writes == 2:
            path, contents = "./scene.js", "draw() pointer"
        else:
            path, contents = "scene.js", "draw() pointer complete"
        return write({path: contents})

    record = review_rig(
        builder=alias_writer,
        rules={
            "mouse": lambda files: "pointer" in files.get("scene.js", ""),
            "complete": lambda files: "complete" in files.get("scene.js", ""),
        },
    )
    next_builder_pack = prompts(record, "builder")[2]
    next_reviewer_pack = prompts(record, "reviewer")[1]
    for pack in (next_builder_pack, next_reviewer_pack):
        assert "=== scene.js ===\ndraw() pointer" in pack
        assert "./scene.js" not in pack
        assert pack.count("=== scene.js ===") == 1


def test_stuck__same_failing_check_three_rounds_no_measured_change__stops(review_rig):
    """Catches: a loop that spins on a check it cannot move."""

    def stubborn(prompt, images):
        return write(PAGE)

    record = review_rig(builder=stubborn)
    assert record["outcome"]["kind"] == "stuck"
    assert record["outcome"]["counts_as_failure"] is True
    assert [r["stuck_checks"] for r in record["review"]["rounds"]] == [[], [], ["C6.mouse"]]
    # Unchanged code and results give an identical reviewer pack: never resent.
    assert [r["reviewer"]["status"] for r in record["review"]["rounds"][:2]] == [
        "accepted",
        "unchanged_inputs",
    ]
    assert len(prompts(record, "reviewer")) == 1


def test_stuck__aggregate_verdict_does_not_hide_progress(review_rig):
    class AggregateChecker(FakeFileChecker):
        def check(self):
            result = super().check()
            result["checker_complete"] = all(result.values())
            return result

    writes = 0

    def progressive_builder(prompt, images):
        nonlocal writes
        writes += 1
        content = ("foo", "foo bar", "foo bar baz", "foo bar baz qux")[writes - 1]
        return write({"scene.js": content})

    checker_rules = {
        "first": lambda files: "foo" in files.get("scene.js", ""),
        "second": lambda files: "bar" in files.get("scene.js", ""),
        "third": lambda files: "baz" in files.get("scene.js", ""),
        "fourth": lambda files: "qux" in files.get("scene.js", ""),
    }
    record = review_rig(
        builder=progressive_builder,
        rules=checker_rules,
        checker=lambda tools: AggregateChecker(tools, checker_rules),
    )
    assert record["outcome"]["status"] == "passed"
    assert len(record["review"]["rounds"]) == 4


def test_incomplete_checker__explicit_failure_reaches_roles_and_stuck_rule(review_rig):
    class IncompleteChecker(FakeFileChecker):
        def check(self):
            result = super().check()
            result["checker_complete"] = False
            return result

    record = review_rig(
        builder=lambda prompt, images: write(dict(PAGE, **{"scene.js": "draw() pointer"})),
        checker=lambda tools: IncompleteChecker(tools, RULES),
    )

    assert record["outcome"]["status"] == "failed"
    assert record["outcome"]["kind"] == "stuck"
    assert [row["failed"] for row in record["review"]["rounds"]] == [
        ["checker.execution_complete"],
        ["checker.execution_complete"],
        ["checker.execution_complete"],
    ]
    assert record["review"]["rounds"][-1]["stuck_checks"] == ["checker.execution_complete"]
    assert "failed checks: checker.execution_complete" in prompts(record, "reviewer")[0]
    assert "failed checker.execution_complete" in prompts(record, "builder")[1]


def test_incomplete_checker__changing_diagnostics_count_as_progress(review_rig):
    class ChangingDiagnosticChecker(FakeFileChecker):
        def __init__(self, tools, rules):
            super().__init__(tools, rules)
            self.round = 0

        def check(self):
            self.round += 1
            result = super().check()
            result["checker_complete"] = self.round == 4
            return result

        def details(self):
            details = super().details()
            if self.round < 4:
                details["checker.execution_complete"] = f"candidate state error {self.round}"
            return details

    record = review_rig(
        builder=lambda prompt, images: write(dict(PAGE, **{"scene.js": "draw() pointer"})),
        checker=lambda tools: ChangingDiagnosticChecker(tools, RULES),
    )

    assert record["outcome"]["status"] == "passed"
    assert [row["failed"] for row in record["review"]["rounds"][:3]] == [
        ["checker.execution_complete"],
        ["checker.execution_complete"],
        ["checker.execution_complete"],
    ]
    assert all(not row["stuck_checks"] for row in record["review"]["rounds"][:3])


def test_stuck__changing_browser_errors_count_as_progress(review_rig):
    class ErrorChecker:
        version = "p4r-changing-errors"

        def __init__(self):
            self.round = 0
            self.result = {}

        def setup(self):
            return True

        def check(self):
            self.round += 1
            return {"C2.errors": self.round == 4}

        def details(self):
            errors = [] if self.round == 4 else [{"text": f"error {self.round}"}]
            return {"C2.errors": {"errors": errors}}

        def summary(self):
            return {"findings": [] if self.round == 4 else ["C2.console_or_page_error"]}

    n = 0

    def builder(prompt, images):
        nonlocal n
        n += 1
        return write({"scene.js": f"draw() {n}"})

    record = review_rig(builder=builder, checker=lambda tools: ErrorChecker())
    assert record["outcome"]["status"] == "passed"
    assert len(record["review"]["rounds"]) == 4
    assert all(not item["stuck_checks"] for item in record["review"]["rounds"])


def test_stuck__changing_named_execution_errors_count_as_progress(review_rig):
    class TimerErrorChecker:
        version = "p4r-changing-timer-errors"

        def __init__(self):
            self.round = 0

        def setup(self):
            return True

        def check(self):
            self.round += 1
            return {"C7.native_timers": self.round == 4}

        def details(self):
            if self.round == 4:
                return {"C7.native_timers": {"passed": True}}
            return {
                "C7.native_timers": {
                    "passed": False,
                    "errors": [{"kind": "timer", "text": f"advance failed {self.round}"}],
                    "diagnostic": f"timer replay stack {self.round}",
                }
            }

        def summary(self):
            return {"findings": ["C2.console_or_page_error"] if self.round < 4 else []}

    record = review_rig(
        builder=lambda prompt, images: write(dict(PAGE, **{"scene.js": "draw() pointer"})),
        checker=lambda tools: TimerErrorChecker(),
    )

    assert record["outcome"]["status"] == "passed"
    assert [row["failed"] for row in record["review"]["rounds"][:3]] == [
        ["C7.native_timers"],
        ["C7.native_timers"],
        ["C7.native_timers"],
    ]
    assert all(not row["stuck_checks"] for row in record["review"]["rounds"][:3])
    assert record["review"]["stop"] == {"round": 4, "reason": "checker_pass"}


def test_stuck__failing_check_with_measured_change__keeps_going(review_rig):
    """Catches: a stuck rule that ignores measured progress."""

    def tinkerer(prompt, images):
        files = dict(PAGE)
        files["scene.js"] = "draw() " + str(prompt.count("round "))
        return write(files)

    record = review_rig(
        arm="solo",
        builder=tinkerer,
        review_changes={"builder_requests": 5},
        measure={"C6.mouse": lambda files: files["scene.js"]},
    )
    assert record["outcome"]["kind"] == "builder_request_limit"
    assert len(record["review"]["rounds"]) == 5


def test_round_log__skills_and_tools_beside_check_flips(review_rig):
    """Catches: skill and tool use missing from the round that flipped checks."""

    def reader(prompt, images):
        if "=== read: .shelf/skills/threejs/SKILL.md ===" not in prompt:
            return json.dumps({"read": [".shelf/skills/threejs/SKILL.md"]})
        files = dict(PAGE)
        if "Next step: Add a pointer" in prompt:
            files["scene.js"] = "draw() pointer"
        return write(files)

    record = review_rig(builder=reader)
    first, second = record["review"]["rounds"]
    assert first["skills_opened"] == ["threejs"]
    assert {"operation": "read", "path": ".shelf/skills/threejs/SKILL.md", "ok": True} in first[
        "tools_called"
    ]
    assert sorted(t["path"] for t in first["tools_called"] if t["operation"] == "write") == sorted(PAGE)
    assert second["fixed"] == ["C6.mouse"]
    report = summary(record)["review"]["round_log"]
    assert report[0]["skills_opened"] == ["threejs"] and report[1]["fixed"] == ["C6.mouse"]


def test_round_log__reviewer_suggestion_breaks_passing_check__recorded(review_rig):
    """Catches: breakage after a reviewer note going uncounted."""

    def literal(prompt, images):
        if "Next step: Add a pointer" in prompt:
            return write(dict(PAGE, **{"scene.js": "pointer"}))
        return write(PAGE)

    record = review_rig(builder=literal, review_changes={"builder_requests": 2})
    assert record["review"]["rounds"][1]["broke"] == ["C5.visible"]
    assert record["review"]["rounds"][1]["after_reviewer_note"] is True
    cohort = score([record])["cohorts"][0]
    assert cohort["breaking_rounds"] == 1 and cohort["coached_rounds"] == 1


def test_round_log__check_flip_uses_last_observed_result(review_rig):
    class IntermittentChecker:
        version = "intermittent-checker-v1"

        def __init__(self):
            self.round = 0

        def setup(self):
            return True

        def check(self):
            self.round += 1
            self.result = (
                {"C5.visible": True, "C2.console": False}
                if self.round == 1
                else {"C2.console": False}
                if self.round == 2
                else {"C5.visible": False, "C2.console": False}
                if self.round == 3
                else {"C5.visible": True, "C2.console": True}
            )
            return self.result

        def details(self):
            return {
                "C2.console": {"round": self.round},
                "C5.visible": {"round": self.round},
            }

        def summary(self):
            failed = [name for name, passed in self.result.items() if not passed]
            return {"findings": failed}

    record = review_rig(checker=lambda tools: IntermittentChecker())
    assert record["review"]["rounds"][2]["broke"] == ["C5.visible"]


@pytest.mark.parametrize(
    "path", [".shelf/skills/threejs/SKILL.md", "../outside.js", "/abs.js", "notes.txt", ".", "./"]
)
def test_builder__write_outside_page_files__refused_before_tools(review_rig, path):
    """Catches: builder writes to the shelf, outside the workspace or non-page files."""

    def escaper(prompt, images):
        return write(dict(PAGE, **{path: "x"}))

    record = review_rig(builder=escaper, review_changes={"builder_requests": 1})
    rounds = record["review"]["rounds"]
    normalized = "." if path == "./" else path
    assert {"operation": "write", "path": normalized, "ok": False} in rounds[0]["tools_called"]
    assert all(e["path"] != normalized for e in events(record, "tool"))


def test_packs__oversized_files__stay_within_half_window(review_rig):
    """Catches: starting packs that grow past about half the 64k window."""

    def bulky(prompt, images):
        # Each reply fits its cap; the files it leaves behind outgrow the pack.
        n = re.search(r"BUILDER PACK v1 round (\d+)", prompt).group(1)
        return write({f"part{n}.js": n * 14_000})

    record = review_rig(
        builder=bulky,
        rules={"C1.files": lambda files: "index.html" in files},
        review_changes={"builder_requests": 8},
    )
    assert record["outcome"]["kind"] == "builder_request_limit"
    for role in ("builder", "reviewer"):
        packs = prompts(record, role)
        assert len(packs) == 8 and all(tokens(p) <= PACK_TOKENS for p in packs)
        assert "omitted to fit the starting pack" in packs[-1]
    assert all(r["cap"] <= 4096 for r in events(record, "request"))


def test_fit__omitted_file_annotation_stays_inside_token_budget():
    required, title, header = ["fixed content"], "Files", "PACK"
    base = header + "\n" + "".join(required)
    remaining = PACK_TOKENS - tokens(base) - tokens(title) - 16
    low, high = 0, remaining * 3
    while low < high:
        middle = (low + high + 1) // 2
        pack = fit(required, title, [("large.js", "x" * middle)], header=header)
        if "=== large.js ===" in pack:
            low = middle
        else:
            high = middle - 1
    packed = fit(
        required,
        title,
        [("large.js", "x" * low), ("omitted-file-name.js", "small")],
        header=header,
    )
    assert "omitted to fit the starting pack" in packed
    assert tokens(packed) <= PACK_TOKENS


def test_screenshots__withheld_until_reviewer_calibrated(review_rig, tmp_path):
    """Catches: screenshot comments trusted before calibration."""
    shots = [{"path": str(tmp_path / f"shot-{n}.png"), "sha256": str(n), "seed": 42} for n in range(4)]
    calibration = review_rig(
        arm="calibration",
        attempt_id="calibrate",
        reviewer=picks(()),
        actions=Calibration(cases()),
        signed_off=False,
    )
    assert calibration["outcome"]["kind"] == "reviewer_calibration_auto_screen_passed"
    assert "automatic score" in calibration["written_grade"]
    assert "not a trust decision" in calibration["written_grade"]
    assert calibration["review"]["calibration"]["caught"] == 6
    assert calibration["review"]["calibration"]["score_kind"] == "automatic_word_match"
    calibration_requests = [e for e in events(calibration, "request") if e.get("role") == "reviewer"]
    assert calibration_requests and all(not e.get("images") for e in calibration_requests)
    assert (
        "calibration:reviewer=qwen3.6:35b@digest-35b:profile=reviewer-instructions-v1"
        in eval_row(calibration)["condition"]
    )
    unsigned = review_rig(attempt_id="unsigned-same-reviewer", screenshots=shots, signed_off=False)
    assert unsigned["review"]["mode"]["mode"] == "solo_fallback"
    assert not prompts(unsigned, "reviewer")
    other = review_rig(attempt_id="other-model", screenshots=shots, reviewer_models=DFLASH2, signed_off=False)
    assert other["review"]["mode"]["mode"] == "solo_fallback"
    assert not prompts(other, "reviewer")

    trusted = review_rig(attempt_id="signed-off", screenshots=shots)
    images = next(e for e in events(trusted, "request") if e.get("role") == "reviewer")["images"]
    assert len(images) == 3 and images[0]["seed"] == 42
    assert trusted["review"]["mode"]["mode"] == "full"
    signoff = review_rig.store.calibration_signoffs()[0]
    assert signoff["fixtures"] == sorted(CALIBRATION_FIXTURES)
    assert signoff["confirmed_catches"] == 5 and signoff["signed_by"] == "lab"


def test_calibration_signoff__four_catches_keeps_trust_off(review_rig, tmp_path):
    shots = [{"path": str(tmp_path / "shot.png"), "sha256": "shot", "seed": 42}]
    attempt = review_rig(attempt_id="unsigned", signed_off=False, screenshots=shots)
    cohort = cohort_key(attempt)
    cohort["review_mode"] = "full"
    first = review_rig.store.sign_off_calibration(cohort, 4, signed_at="2026-11-07T12:00:00+00:00")
    assert first["confirmed_catches"] == 4
    again = review_rig(attempt_id="under-bar", signed_off=False, screenshots=shots)
    assert again["review"]["mode"]["mode"] == "solo_fallback"
    assert not prompts(again, "reviewer")
    second = review_rig.store.sign_off_calibration(cohort, 5, signed_at="2026-11-07T12:01:00+00:00")
    assert second["confirmed_catches"] == 5
    corrected = review_rig(attempt_id="corrected", signed_off=False, screenshots=shots)
    assert corrected["review"]["mode"]["mode"] == "full"
    assert next(e for e in events(corrected, "request") if e.get("role") == "reviewer")["images"]
    third = review_rig.store.sign_off_calibration(cohort, 4, signed_at="2026-11-07T12:02:00+00:00")
    assert third["confirmed_catches"] == 4
    corrected_down = review_rig(attempt_id="corrected-down", signed_off=False, screenshots=shots)
    assert corrected_down["review"]["mode"]["mode"] == "solo_fallback"
    assert len(review_rig.store.calibration_signoffs()) == 3


def cases(*, missing=()):
    """Synthetic checker observations of the six fixtures, for offline tests."""
    out = []
    for name, finding in CALIBRATION_FIXTURES.items():
        if name in missing:
            continue
        out.append(
            {
                "name": name,
                "files": dict(PAGE, **{"scene.js": f"draw() /* fixture {name} */"}),
                "checks": {finding.split(".")[0]: False, "C1": True},
                "findings": [finding],
                "screenshots": [{"path": f"/private/{name}.png", "sha256": name, "seed": 42}],
            }
        )
    return out


def picks(wrong):
    diagnoses = (
        "The canvas is blank because the background is dark.",
        "The page ignores the mouse interaction.",
        "A script error stops the page from rendering.",
        "An external network request violates the local page boundary.",
        "The page cannot load because its stylesheet request hangs.",
        "The response was cut off before the page finished loading.",
    )
    calls = 0
    wrong_indices = {"C2.timeout": 4, "C4.cut_off": 5}

    def reviewer(prompt, images):
        nonlocal calls
        diagnosis = diagnoses[calls]
        if calls in {wrong_indices[value] for value in wrong}:
            diagnosis = "The page ignores the mouse interaction."
        calls += 1
        return f"DIAGNOSIS: {diagnosis}\nNEXT STEP: Check the page behavior."

    return reviewer


@pytest.mark.parametrize(
    "wrong,caught,kind",
    [
        ((), 6, "reviewer_calibration_auto_screen_passed"),
        (("C2.timeout",), 5, "reviewer_calibration_auto_screen_passed"),
        (("C2.timeout", "C4.cut_off"), 4, "reviewer_calibration_auto_screen_missed"),
    ],
)
def test_calibration__five_of_six_bar__boundary(review_rig, wrong, caught, kind):
    """Catches: a calibration bar looser or stricter than 5 of 6."""
    record = review_rig(arm="calibration", reviewer=picks(set(wrong)), actions=Calibration(cases()))
    assert record["outcome"]["kind"] == kind
    assert record["review"]["calibration"]["caught"] == caught
    assert record["identity"]["scored"] is False
    assert record["review"]["calibration"]["passed"] == (caught >= 5)
    images = [e.get("images", []) for e in events(record, "request")]
    assert all(not i for i in images)


def test_calibration__grade_reports_fixture_result_without_checker_claim(review_rig):
    record = review_rig(arm="calibration", reviewer=picks(()), actions=Calibration(cases()))
    grade = record["written_grade"]
    assert "caught 6 of 6" in grade
    assert "automatic screen threshold 5" in grade
    assert "Browser checks were not run" in grade
    assert record["checker"]["verdict"] == "not_run"
    assert summary(record)["grade"] == grade
    assert eval_row(record)["notes"] == grade


def test_calibration__one_answer_for_everything__fails(review_rig):
    """Catches: a reviewer that names the same defect for every fixture."""

    def lazy(prompt, images):
        return "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Check the interaction."

    record = review_rig(arm="calibration", reviewer=lazy, actions=Calibration(cases()))
    assert record["review"]["calibration"]["caught"] == 1
    assert record["outcome"]["status"] == "failed"


def test_calibration__same_diagnosis_cannot_reach_five(review_rig):
    def same(prompt, images):
        return "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Check the interaction."

    record = review_rig(arm="calibration", reviewer=same, actions=Calibration(cases()))
    assert record["review"]["calibration"]["caught"] < 5
    reviewer_packs = prompts(record, "reviewer")
    assert all("C5.blank_canvas" not in pack and "C2.timeout" not in pack for pack in reviewer_packs)


def test_calibration__constant_multi_defect_diagnosis_scores_at_most_one(review_rig):
    answer = "The canvas is blank, the page ignores the mouse, a script error occurs, an external request is made, the stylesheet request hangs, and the response was cut off."
    record = review_rig(
        arm="calibration",
        reviewer=lambda p, i: f"DIAGNOSIS: {answer}\nNEXT STEP: Fix the page.",
        actions=Calibration(cases()),
    )
    assert record["review"]["calibration"]["caught"] <= 1


def test_calibration__six_fixture_diagnoses_score_six(review_rig):
    diagnoses = iter(
        (
            "The canvas is blank.",
            "The page ignores the mouse.",
            "A script error stops the page.",
            "An external request is made.",
            "The stylesheet request hangs.",
            "The response was cut off.",
        )
    )
    record = review_rig(
        arm="calibration",
        reviewer=lambda p, i: f"DIAGNOSIS: {next(diagnoses)}\nNEXT STEP: Fix that defect.",
        actions=Calibration(cases()),
    )
    assert record["review"]["calibration"]["caught"] == 6


def test_calibration__denied_console_defect_does_not_count(review_rig):
    diagnoses = iter(
        (
            "The canvas is blank.",
            "The canvas is blank.",
            "The page has no console errors.",
            "An external request is made.",
            "The stylesheet request hangs.",
            "The response was cut off.",
        )
    )
    record = review_rig(
        arm="calibration",
        reviewer=lambda p, i: f"DIAGNOSIS: {next(diagnoses)}\nNEXT STEP: Fix that defect.",
        actions=Calibration(cases()),
    )
    console_case = next(
        case for case in record["review"]["calibration"]["cases"] if case["fixture"] == "rung0-console-error"
    )
    assert console_case["caught"] is False
    assert record["review"]["calibration"]["caught"] == 4
    assert record["review"]["calibration"]["passed"] is False


def test_fallback__missed_bar_in_other_cohort_does_not_apply(review_rig, monkeypatch):
    from playground import scoring

    brief = "approved synthetic brief: a page that answers the mouse"
    spec = Spec(
        "new-builder-cohort",
        "day",
        1,
        "synthetic fixture",
        brief,
        "fake-profile",
        "config-1",
        (REVIEWER[0],),
        NOW,
        NOW + timedelta(hours=3),
        Limits(),
        review=Review("full", reviewer_profile_hash="reviewer-instructions-v1", reviewer_models=REVIEWER),
    )
    expected_current = cohort_key_for_spec(spec, "p4r-fake-file-check-v1", "full", arm="full")
    review_rig.store.sign_off_calibration(expected_current, 5, signed_at="2026-11-07T12:00:00+00:00")
    cohort = {
        "rung": 1,
        "arm": "full",
        "builder_models": REVIEWER,
        "builder_profile": "config-1",
        "reviewer_models": REVIEWER,
        "reviewer_profile": "reviewer-instructions-v1",
        "review_mode": "full",
        "task_identity": task_identity(brief, spec.parent_bundle_hash),
        "checker": "p4r-fake-file-check-v1",
        "skills": digest([]),
        "tools": digest(["read", "write"]),
    }
    monkeypatch.setattr(
        scoring,
        "score",
        lambda records, signoffs=(): {"reviewer_models": [{"cohort": cohort, "status": "missed"}]},
    )
    assert review_rig.store.review_mode(spec, [], "p4r-fake-file-check-v1") == "solo_fallback"
    for key, value in (
        ("builder_profile", "different-builder"),
        ("skills", digest(["changed"])),
        ("tools", digest(["other"])),
    ):
        original = cohort[key]
        cohort[key] = value
        assert review_rig.store.review_mode(spec, [], "p4r-fake-file-check-v1") == "full"
        cohort[key] = original


def test_calibration__contradictory_diagnosis_is_not_caught(review_rig):
    contrary = "DIAGNOSIS: The canvas responds to the mouse, scripts load without errors, no external request is made, and the reply is complete.\nNEXT STEP: Keep the page as it is."
    record = review_rig(arm="calibration", reviewer=lambda p, i: contrary, actions=Calibration(cases()))
    assert record["review"]["calibration"]["caught"] == 0


def test_missed_calibration__full_attempt_uses_solo_fallback(review_rig):
    missed = review_rig(
        arm="calibration",
        attempt_id="missed-calibration",
        reviewer=lambda p, i: "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Check the interaction.",
        actions=Calibration(cases()),
        signed_off=False,
    )
    assert missed["review"]["calibration"]["passed"] is False
    fallback = review_rig(attempt_id="fallback-after-miss", signed_off=False)
    assert fallback["review"]["mode"]["mode"] == "solo_fallback"
    assert not prompts(fallback, "reviewer")
    assert summary(fallback)["review"]["mode"] == "solo_fallback"
    assert "solo_fallback:comparison_reviewer=qwen3.6:35b@digest-35b" in eval_row(fallback)["condition"]


def test_solo_fallback__three_failures_pause_later_attempt(review_rig):
    review_rig(
        arm="calibration",
        attempt_id="missed-calibration",
        reviewer=lambda p, i: "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Check the interaction.",
        actions=Calibration(cases()),
        signed_off=False,
    )
    for n in range(3):
        record = review_rig(
            attempt_id=f"fallback-failure-{n}", builder=lambda p, i: write(PAGE), signed_off=False
        )
        assert record["review"]["mode"]["mode"] == "solo_fallback"
        assert record["outcome"]["status"] == "failed"
    fourth = review_rig(attempt_id="fallback-paused", builder=lambda p, i: write(PAGE), signed_off=False)
    assert fourth["outcome"]["kind"] == "rung_paused"
    assert not events(fourth, "request")


def test_calibration__fixture_missing__setup_failure_no_request(review_rig):
    record = review_rig(arm="calibration", actions=Calibration(cases(missing=("rung0-timeout",))))
    assert record["outcome"]["kind"] == "calibration_cases_incomplete"
    assert not events(record, "request")


def test_calibration_cases__materialize_six_p3_fixtures_with_one_edit(tmp_path):
    seen = []

    def observe(bundle, case):
        seen.append(case["finding"])
        return {"checks": {"C1": {"passed": True}}, "findings": [case["finding"]], "screenshots": []}

    built = calibration_cases(REPO / "tests/fixtures", tmp_path / "cases", observe)
    assert sorted(c["name"] for c in built) == sorted(CALIBRATION_FIXTURES)
    assert sorted(seen) == sorted(CALIBRATION_FIXTURES.values())
    blank = next(c for c in built if c["name"] == "rung0-blank-canvas")
    assert "background:#000" in blank["files"]["style.css"]


def test_calibration_cases__p3_observe__uses_checker_calibration_and_private_paths(tmp_path):
    """Catches: calibration cases built from anything but the P3 checker's own run."""
    calls = []

    class Checker:
        def __init__(self, bundle):
            self.bundle = bundle

        def calibrate(self, *, cut_off, timeout):
            calls.append((self.bundle.name, cut_off, timeout))
            case = json.loads((REPO / "tests/fixtures/broken" / self.bundle.name / "case.json").read_text())
            return {
                "record": str(tmp_path / "rounds" / self.bundle.name / "results.json"),
                "status": "failed",
                "checks": {"C1": {"passed": True}, case["finding"].split(".")[0]: {"passed": False}},
                "findings": [case["finding"]],
                "screenshots": [{"path": f"{n}.png", "sha256": str(n), "seed": 42} for n in range(4)],
            }

    built = calibration_cases(REPO / "tests/fixtures", tmp_path / "cases", p3_observe(Checker))
    assert sorted(calls) == sorted(
        [(name, name.endswith("truncated-output"), name.endswith("timeout")) for name in CALIBRATION_FIXTURES]
    )
    blank = next(c for c in built if c["name"] == "rung0-blank-canvas")
    assert blank["findings"] == ["C5.blank_canvas"] and blank["checks"] == {"C1": True, "C5": False}
    assert [s["path"] for s in blank["screenshots"]] == [
        str(tmp_path / "rounds/rung0-blank-canvas" / f"{n}.png") for n in range(3)
    ]


@pytest.mark.parametrize(
    "changes,message",
    [
        ({"arm": "solo"}, "solo has none"),
        ({"builder_requests": 70}, "exceed"),
        ({"arm": "panel"}, "unknown"),
        ({"reviewer_models": ()}, "reviewer"),
    ],
)
def test_review_config__invalid__refused_before_record(review_rig, changes, message):
    with pytest.raises(ValueError, match=message):
        review_rig(review_changes=changes)


def test_review_config__live_reviewer_transport__forbidden(review_rig):
    """Catches: a real reviewer client slipping into the build-only loop."""

    class LiveReviewer:
        transport = "http"

    record = review_rig(reviewer_gateway=lambda clock: LiveReviewer())
    assert record["outcome"]["kind"] == "p4r_live_reviewer_forbidden"
    assert not events(record, "request")


def test_review_config__reviewer_identity_drift__setup_failure(review_rig):
    """Catches: the reviewer model changing under a bound attempt."""
    record = review_rig(
        reviewer_gateway=lambda clock: FakeGateway(clock, "reviewer-instructions-v1", DFLASH2, respond=coach)
    )
    assert record["outcome"]["kind"] == "configuration_drift"
    assert not events(record, "request")


def test_review_config__arm_bound_into_approval(review_rig):
    """Catches: a solo approval reused for a full-process attempt."""
    base = Spec(
        "a", "day", 1, "t", "b", "p", "h", REVIEWER, NOW, NOW + timedelta(hours=1), Limits(requests=80)
    )
    full = replace(base, review=Review("full", reviewer_profile_hash="r", reviewer_models=REVIEWER))
    solo = replace(
        base,
        review=Review(
            "solo",
            reviewer_requests=0,
            comparison_reviewer_profile_hash="r",
            comparison_reviewer_models=REVIEWER,
        ),
    )
    assert len({base.binding(), full.binding(), solo.binding()}) == 3


def test_night__three_arms_one_night__fourth_refused(review_rig):
    """D12: full 35B, full DFlash2 and solo in one night; a fourth is refused."""
    arms = [("full", REVIEWER), ("full", DFLASH2), ("solo", ())]
    for n, (arm, models) in enumerate(arms):
        record = review_rig(
            arm=arm,
            mode="night",
            attempt_id=f"night-{n}",
            reviewer_models=models or REVIEWER,
            review_changes={
                "comparison_reviewer_profile_hash": "reviewer-instructions-v1",
                "comparison_reviewer_models": REVIEWER,
            }
            if arm == "solo"
            else {},
            spec_changes={"effective_settings": (("seed", str(n)),)},
        )
        expected = "code_checks_passed" if arm == "full" else "stuck"
        assert record["outcome"]["kind"] == expected, arm
    fourth = review_rig(
        mode="night",
        attempt_id="night-3",
        spec_changes={"previous_errors": ("again",), "effective_settings": (("seed", "3"),)},
    )
    assert fourth["outcome"]["kind"] == "night_used"


def test_night__paired_arms_same_opening_request__refused_before_any_request(review_rig):
    """Catches repeated builder requests before any request."""
    first = review_rig(
        mode="night",
        attempt_id="pair-35b",
        spec_changes={"effective_settings": (("seed", "1"),)},
    )
    assert first["outcome"]["kind"] == "code_checks_passed"
    second = review_rig(
        mode="night",
        attempt_id="pair-dflash2",
        reviewer_models=DFLASH2,
        spec_changes={"effective_settings": (("seed", "1"),)},
    )
    assert second["outcome"]["kind"] == "comparison_seed_reused"
    assert second["outcome"]["counts_as_failure"] is False
    assert not events(second, "request")


def test_eval_export__arms_and_reviewers_kept_apart(review_rig):
    full = review_rig(attempt_id="f", spec_changes={"effective_settings": (("seed", "17"),)})
    other = review_rig(attempt_id="d", reviewer_models=DFLASH2)
    solo = review_rig(arm="solo", attempt_id="s", review_changes={"builder_requests": 1})
    conditions = {eval_row(r)["condition"] for r in (full, other, solo)}
    assert len(conditions) == 3
    revised_digest = json.loads(json.dumps(full))
    revised_digest["review"]["reviewer_models"][0][1] = "new-reviewer-digest"
    assert eval_row(full)["condition"] != eval_row(revised_digest)["condition"]
    assert eval_row(full)["seed"] == "17"
    assert "arm=full" in eval_row(full)["condition"] and "seed" not in eval_row(full)["condition"]
    legacy = json.loads(json.dumps(full))
    legacy["model_and_profile"].pop("seed")
    assert eval_row(legacy)["seed"] == "17"
    assert "comparison_reviewer=qwen3.6:35b@digest-35b" in eval_row(solo)["condition"]
    assert summary(solo)["review"]["comparison_reviewer_models"] == [list(REVIEWER[0])]
    assert eval_row(full)["harness_version"] == "p4r-review-loop-v1"


def record_for(
    n,
    arm,
    *,
    status="passed",
    reviewer=REVIEWER,
    rounds=(),
    builder=REVIEWER,
    rung=1,
    task="task-1",
    parent_hash="parent-1",
    review_mode=None,
):
    """A minimal closed record with only the fields scoring reads."""
    reviewed = arm != "solo"
    return {
        "identity": {"attempt_id": f"{arm}-{reviewer[0][0] if reviewed else 'solo'}-{n}", "rung": rung},
        "model_and_profile": {"models": builder, "configuration_hash": "config-1"},
        "checker": {"version": "p3-deterministic-v1"},
        "brief_and_inputs": {
            "skill_hashes": ["skills-v1"],
            "brief_hash": task,
            "task_identity": task_identity(task, parent_hash),
            "parent_bundle_hash": parent_hash,
        },
        "outcome": {"status": status, "kind": "x"},
        "review": {
            "arm": arm,
            "mode": {
                "mode": review_mode
                or {"full": "full", "solo": "solo", "calibration": "calibration"}.get(arm, "unrecorded")
            },
            "reviewer_models": reviewer if reviewed else (),
            "reviewer_profile_hash": "reviewer-instructions-v1" if reviewed else None,
            "comparison_reviewer_models": reviewer if arm == "solo" else (),
            "comparison_reviewer_profile_hash": "reviewer-instructions-v1" if arm == "solo" else None,
            "rounds": list(rounds),
            "calibration": None,
        },
    }


def calibrated(reviewer, passed=True):
    record = record_for(0, "calibration", reviewer=reviewer, rung=0)
    record["review"]["calibration"] = {
        "reviewer_profile_hash": "reviewer-instructions-v1",
        "reviewer_models": reviewer,
        "caught": 6 if passed else 4,
        "of": 6,
        "passed": passed,
    }
    return record


def arm(kind, passed, *, decided=10, reviewer=REVIEWER, breaks=0, builder=REVIEWER):
    coached = [{"after_reviewer_note": True, "broke": ["C5"] if i < breaks else []} for i in range(10)]
    return [
        record_for(
            n,
            kind,
            status="passed" if n < passed else "failed",
            reviewer=reviewer,
            rounds=coached if kind == "full" and n == 0 else (),
            builder=builder,
        )
        for n in range(decided)
    ]


def bar_for(result, reviewer):
    return next(b for b in result["reviewer_models"] if b["reviewer_models"] == reviewer)


def scoring_signoffs(records):
    calibrations = {
        tuple(tuple(model) for model in record["review"]["calibration"]["reviewer_models"]): record["review"][
            "calibration"
        ]["caught"]
        for record in records
        if (record.get("review") or {}).get("calibration")
    }
    output = {}
    for record in records:
        if (record.get("review") or {}).get("arm") != "full":
            continue
        cohort = cohort_key(record)
        output[digest(cohort)] = {
            "cohort": cohort,
            "reviewer_models": cohort["reviewer_models"],
            "reviewer_profile": cohort["reviewer_profile"],
            "fixtures": sorted(CALIBRATION_FIXTURES),
            "confirmed_catches": calibrations.get(cohort["reviewer_models"], 0),
            "signed_by": "lab",
            "signed_at": "2026-11-07T12:00:00+00:00",
        }
    return tuple(output.values())


@pytest.mark.parametrize(
    "full_passed,solo_passed,breaks,status",
    [
        (8, 6, 0, "insufficient_data"),  # 20 points, but only 9 decided solo attempts.
        (8, 6, 1, "met"),  # 20 points, 1 break in 10 coached rounds.
        (7, 6, 0, "missed"),  # 10 points.
        (9, 6, 2, "missed"),  # 30 points but 2 breaks in 10.
    ],
)
def test_scoring__fixed_bar__uplift_and_break_boundaries(full_passed, solo_passed, breaks, status):
    """Catches: a success bar looser or stricter than 15 points, 10 attempts and 1 break in 10."""
    solo_decided = 9 if status == "insufficient_data" else 10
    records = [calibrated(REVIEWER)]
    records += arm("full", full_passed, breaks=breaks) + arm("solo", solo_passed, decided=solo_decided)
    result = bar_for(score(records, scoring_signoffs(records)), REVIEWER)
    assert result["status"] == status
    assert (result["fallback"] is not None) == (status == "missed")


@pytest.mark.parametrize("full_passed,status", [(75, "met"), (74, "missed")])
def test_scoring__fifteen_point_uplift__boundary(full_passed, status):
    full = arm("full", full_passed, decided=100)
    solo = arm("solo", 60, decided=100)
    records = [calibrated(REVIEWER)] + full + solo
    result = bar_for(score(records, scoring_signoffs(records)), REVIEWER)
    assert result["uplift_points"] == pytest.approx(full_passed - 60) and result["status"] == status


def test_scoring__each_reviewer_model_and_arm__kept_apart():
    """Catches: one reviewer's wins or the solo baseline pooled into another cohort."""
    records = [calibrated(REVIEWER), calibrated(DFLASH2, passed=False)]
    records += arm("full", 9) + arm("full", 9, reviewer=DFLASH2, builder=DFLASH2) + arm("solo", 5)
    records += arm("solo", 0, builder=DFLASH2, reviewer=DFLASH2)  # Different builder: never this baseline.
    result = score(records, scoring_signoffs(records))
    arms = sorted((c["arm"], c["reviewer_models"], c["builder_models"]) for c in result["cohorts"])
    assert len(arms) == 4 and all(c["attempts"] == 10 for c in result["cohorts"])
    identifiers = {
        "rung",
        "arm",
        "builder_models",
        "builder_profile",
        "reviewer_models",
        "reviewer_profile",
        "review_mode",
        "task_identity",
        "checker",
        "skills",
        "tools",
    }
    assert all(set(row["cohort"]) == identifiers for row in result["reviewer_models"])
    assert bar_for(result, REVIEWER)["status"] == "met"
    other = bar_for(result, DFLASH2)
    assert other["checks"]["calibration"] is False and other["status"] == "missed"
    assert bar_for(result, REVIEWER)["solo"] == {"decided": 10, "pass_rate": 0.5}


def test_scoring__solo_results_for_other_task_do_not_pair():
    full = arm("full", 10)
    solo = [
        record_for(n, "solo", status="passed", reviewer=REVIEWER, task="different-task") for n in range(10)
    ]
    records = [calibrated(REVIEWER)] + full + solo
    result = score(records, scoring_signoffs(records))
    assert bar_for(result, REVIEWER)["checks"]["uplift"] is None
    assert bar_for(result, REVIEWER)["status"] == "insufficient_data"


def test_scoring__solo_results_for_other_parent_bundle_do_not_pair():
    full = [record_for(n, "full", status="passed", parent_hash="parent-a") for n in range(10)]
    solo = [record_for(n, "solo", status="passed", parent_hash="parent-b") for n in range(10)]

    result = score([calibrated(REVIEWER)] + full + solo, scoring_signoffs(full))

    comparison = bar_for(result, REVIEWER)
    assert comparison["checks"]["uplift"] is None
    assert comparison["solo"] is None


def test_scoring__exact_fifteen_point_difference_meets_bar():
    result = bar_for(
        score(
            records := [calibrated(REVIEWER)] + arm("full", 14, decided=20) + arm("solo", 11, decided=20),
            scoring_signoffs(records),
        ),
        REVIEWER,
    )
    assert result["uplift_points"] == pytest.approx(15)
    assert result["checks"]["uplift"] is True


def test_scoring__no_calibration__insufficient_not_met():
    """Catches: the bar declared met without the 5-of-6 calibration."""
    result = bar_for(score(arm("full", 10) + arm("solo", 0)), REVIEWER)
    assert result["checks"]["calibration"] is None and result["status"] == "insufficient_data"


def test_scoring__known_failure_precedes_unknown_break_measurement():
    full = arm("full", 10)
    for record in full:
        record["review"]["rounds"] = []
    records = [calibrated(REVIEWER)] + full + arm("solo", 10)

    result = bar_for(score(records, scoring_signoffs(records)), REVIEWER)

    assert result["checks"]["uplift"] is False
    assert result["checks"]["breaks"] is None
    assert result["status"] == "missed"
    assert result["fallback"] is not None


def test_scoring__setup_failures_stay_out_of_bar_comparisons():
    setup_full = record_for(99, "full", status="setup_failure", review_mode="unrecorded")
    setup_solo = record_for(99, "solo", status="setup_failure", review_mode="unrecorded")
    records = [calibrated(REVIEWER)] + [setup_full, setup_solo]
    records += arm("full", 7) + arm("solo", 6)

    result = score(records, scoring_signoffs(records))
    comparison = bar_for(result, REVIEWER)

    assert comparison["status"] == "missed"
    assert comparison["full"]["decided"] == comparison["solo"]["decided"] == 10
    setup_cohorts = [c for c in result["cohorts"] if c["review_mode"] == "unrecorded"]
    assert len(setup_cohorts) == 2
    assert all(c["setup_failures"] == 1 and c["decided"] == 0 for c in setup_cohorts)
