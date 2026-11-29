"""Real local browser calibration. No install, download, model or outside fetch."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from playground.checker import BrowserChecker
from playground.contracts import Reading, Spec
from playground.records import Records

pytestmark = pytest.mark.browser
REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests/fixtures"
GOOD = ["rung0-interactive", "rung1-triangle", "rung2-bottle", "rung3-regatta"]
CASES = sorted((FIXTURES / "broken").glob("rung*/case.json"))


@pytest.fixture(scope="module")
def factory(tmp_path_factory):
    config = os.environ.get("PLAYGROUND_BROWSER_CONFIG")
    if not config:
        pytest.skip(
            "requires approved local browser host: set PLAYGROUND_BROWSER_CONFIG; browser coverage is unverified here"
        )
    host = json.loads(Path(config).read_text())
    base = Path(os.environ.get("PLAYGROUND_PROOF_ROOT", tmp_path_factory.mktemp("browser-proof")))
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    import tempfile

    base = Path(tempfile.mkdtemp(prefix="calibration-", dir=base))
    records = Records(base / "records", REPO)
    parent = None
    serial = 0

    def create(rung, case=None, fixture=None):
        nonlocal serial
        serial += 1
        bundle = base / f"candidate-{serial}"
        shutil.copytree(fixture or FIXTURES / "known-good" / GOOD[rung], bundle)
        if rung == 3 and parent:
            shutil.copytree(parent.bundle, bundle / "parent")
        now = datetime(2026, 11, 5, 16, tzinfo=timezone.utc)
        spec = Spec(
            f"calibration-{serial}",
            "day",
            rung,
            "synthetic fixture",
            "approved fixture calibration",
            "fake-profile",
            "synthetic",
            (("fake", "no-model"),),
            now,
            now + timedelta(hours=2),
        )
        if rung == 3 and parent:
            parent_record = records.read(parent.attempt_id)
            spec = replace(
                spec,
                parent_attempt=parent.attempt_id,
                parent_bundle_hash=parent_record["checker"]["bundle_sha256"],
            )
        if case:
            changes = case.get("changes", []) + ([case["change"]] if case.get("change") else [])
            for change in changes:
                target = bundle / change["file"]
                source = target.read_text()
                assert source.count(change["from"]) == 1, change
                target.write_text(source.replace(change["from"], change["to"]))
            if append_css := case.get("append_css"):
                with (bundle / "style.css").open("a") as style:
                    style.write("\n" + append_css + "\n")
            if extra := case.get("extra"):
                (bundle / extra).write_text("unapproved asset")
            if remove := case.get("remove"):
                (bundle / remove).unlink()
            if case.get("missing_parent"):
                spec = replace(spec, parent_bundle_hash=None)
        records.start(spec, now)
        if not (case or {}).get("missing_trace"):
            records.event(spec.attempt_id, "memory", vars(Reading(0, 32, own_gib=0.1, tool_gib=0.1)), now, 0)
        checker = BrowserChecker(
            host=host,
            bundle=bundle,
            records=records,
            attempt_id=spec.attempt_id,
            rung=rung,
            parent=spec.parent_attempt,
        )
        if (case or {}).get("broken_setup"):
            checker.host = dict(host, chromium=str(base / "missing-browser" / "chrome"))
        return checker

    parent = create(2)
    assert parent.setup(), parent.last_result
    checks = parent.check()
    assert all(checks.values()), parent.last_result
    records.event(
        parent.attempt_id,
        "checker",
        {
            "version": parent.version,
            "verdict": "passed",
            "checks": checks,
            "setup": "passed",
            **parent.summary(),
        },
    )
    records.finish(
        parent.attempt_id, datetime(2026, 11, 5, 16, tzinfo=timezone.utc), "passed", "code_checks_passed"
    )
    return create


def assert_evidence(result):
    file = Path(result["record"])
    saved = json.loads(file.read_text())
    assert saved["seed"] == 42
    assert len(saved["screenshots"]) <= 3
    assert saved["browser_reaped"] is True
    for screenshot in saved["screenshots"]:
        png = file.parent / screenshot["path"]
        assert screenshot["width"] == 512 and screenshot["height"] == 384
        assert hashlib.sha256(png.read_bytes()).hexdigest() == screenshot["sha256"]
        assert png.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("rung", range(4))
def test_browser__known_good_rungs__all_rules_pass_and_private_evidence_saved(factory, rung):
    checker = factory(rung)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    result = checker.last_result
    assert result["status"] == "passed" and result["findings"] == []
    assert len(result["screenshots"]) == 3
    assert result["checks"]["C1"]["webgl"]
    if rung == 3:
        profile = result["checks"]["P1"]
        assert profile["windSettings"] == 73
        expected = {(0, 0)} | {
            (strength, heading) for strength in (0.25, 0.5, 1) for heading in range(0, 360, 15)
        }
        actual = {
            (sample["strength"], round(sample["angle"] * 180 / 3.141592653589793))
            for sample in profile["settings"]
        }
        assert actual == expected
        assert all(
            sample["steps"] == 7200 and set(sample["boats"]) == {"player", "rival"}
            for sample in profile["settings"]
        )
        assert all(result["checks"][f"P{i}"]["passed"] for i in range(1, 11))
    assert_evidence(result)


def test_browser__object_key_order_does_not_change_wind_equality(factory):
    case = {
        "change": {
            "file": "physics.js",
            "from": "wind:options.wind||{angle:0,strength:1}",
            "to": "wind:options.wind?{strength:options.wind.strength,angle:options.wind.angle}:{strength:1,angle:0}",
        }
    }
    checker = factory(2, case)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


def test_browser__unequal_boat_radii__boundary_replays_use_each_radius(factory):
    case = {
        "change": {
            "file": "physics.js",
            "from": "radius:1};",
            "to": "radius:id==='rival'?2:1};",
        }
    }
    checker = factory(3, case)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


def test_browser__boundary_buoy_corner__p1_finds_collision_free_replay(factory):
    case = json.loads((FIXTURES / "known-good/rung3-boundary-buoy/case.json").read_text())
    checker = factory(3, case)
    assert checker.setup(), checker.last_result
    result = checker.calibrate(rule="P1")
    assert result["status"] == "calibration_passed", result
    assert result["findings"] == []


def test_browser__bottle_drawn_by_child__visible_bottle_passes(factory):
    case = json.loads((FIXTURES / "known-good/rung2-bottle-children/case-visible-child.json").read_text())
    checker = factory(2, case)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


def test_browser__glyph_ink_in_child__blanking_preserves_background(factory):
    case = json.loads((FIXTURES / "known-good/rung1-child-glyph-ink/case.json").read_text())
    checker = factory(1, case)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


def test_browser__crosswind_checks__ignore_default_heading(factory):
    case = {
        "change": {
            "file": "physics.js",
            "from": "const heading=options.headings?.[id]??Math.PI/2,speed=",
            "to": "const heading=options.headings?.[id]??0,speed=",
        }
    }
    checker = factory(2, case)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


@pytest.mark.parametrize("axis", ["X", "Z"])
def test_browser__composed_rotation__alternate_axes_pass(factory, axis):
    case = {
        "change": {
            "file": "scene.js",
            "from": "root.style.transform=`rotateY(${rotation}rad)`;",
            "to": f"root.style.transform=`rotate{axis}(${{rotation}}rad)`;",
        }
    }
    checker = factory(1, case)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.parent.name)
def test_browser__one_defect_fixture__exact_expected_finding(factory, path):
    case = json.loads(path.read_text())
    checker = factory(case["rung"], case)
    ready = checker.setup()
    if case.get("broken_setup"):
        assert ready is False
        result = checker.last_result
    else:
        assert ready, checker.last_result
        result = checker.calibrate(
            rule=case.get("calibration_rule"),
            cut_off=case.get("cut_off", False),
            timeout=case.get("timeout", False),
        )
    assert result["status"] in ("failed", "setup_failure"), result
    assert result["findings"] == [case["finding"]], result
    assert_evidence(result)


@pytest.mark.parametrize("termination", ["cancel", "crash"])
def test_browser__controller_stops_during_page_load__owned_browser_group_exits(factory, termination):
    checker = factory(0)
    assert checker.setup()
    script = checker.bundle / "scene.js"
    script.write_text(script.read_text() + "\nwhile(true){}\n")
    result = {}
    thread = threading.Thread(target=lambda: result.update(checker.calibrate()))
    thread.start()
    until = time.monotonic() + 15
    receipt = None
    while time.monotonic() < until:
        if (
            checker.output
            and (checker.output / "owned-browser.json").exists()
            and (checker.output / "results.json").exists()
            and checker.process.poll() is None
        ):
            try:
                ready = (
                    json.loads((checker.output / "results.json").read_text())["checks"]
                    .get("C1", {})
                    .get("passed")
                )
            except (ValueError, KeyError):
                ready = False
            if ready:
                receipt = json.loads((checker.output / "owned-browser.json").read_text())
                break
        time.sleep(0.02)
    assert receipt is not None
    groups = subprocess.run(
        ["/bin/ps", "-axo", "pid=,pgid="], capture_output=True, text=True, check=True
    ).stdout
    members = [int(line.split()[0]) for line in groups.splitlines() if int(line.split()[1]) == receipt["pid"]]
    assert len(members) >= 2  # The guardian and actual Chromium child must both exist.
    if termination == "crash":
        os.kill(checker.process.pid, signal.SIGKILL)
    else:
        assert checker.cancel()
    thread.join(5)
    assert not thread.is_alive()
    until = time.monotonic() + 2
    while time.monotonic() < until:
        alive = []
        for pid in members:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
        if not alive:
            break
        time.sleep(0.02)
    else:
        pytest.fail(f"owned browser group members survived controller loss: {alive}")
    assert result["status"] != "passed"


@pytest.mark.parametrize("stop_reason", ["own_memory_limit", "captain_activity", "protected_job"])
def test_browser__long_check__runner_enforces_memory_and_priority(factory, stop_reason):
    from playground.contracts import Approval
    from playground.fakes import FakeGateway, FakeHost, FakeTools
    from playground.runner import Services, run_attempt

    sample = factory(0)
    records = sample.records
    identity = sample.attempt_id + "-guard"
    origin = datetime(2026, 11, 5, 16, tzinfo=timezone.utc)

    class Clock:
        started = time.monotonic()

        def monotonic(self):
            return time.monotonic() - self.started

        def now(self):
            return origin + timedelta(seconds=self.monotonic())

        def sleep(self, seconds):
            time.sleep(seconds)

    clock = Clock()

    class Host(FakeHost):
        signal_at = None

        def candidate_ready(self):
            started = [e for e in records.read(identity)["log"] if e["kind"] == "checker_started"]
            if len(started) < 2:
                return False
            file = Path(started[-1]["data"]["ownership_path"]).parent / "results.json"
            try:
                ready = json.loads(file.read_text())["checks"].get("C1", {}).get("passed")
            except (OSError, ValueError, KeyError):
                return False
            if ready and self.signal_at is None:
                self.signal_at = clock.monotonic()
            return bool(ready)

        def memory(self):
            reading = super().memory()
            return (
                replace(reading, own_gib=11)
                if stop_reason == "own_memory_limit" and self.candidate_ready()
                else reading
            )

        def priority(self):
            priority = super().priority()
            if stop_reason != "own_memory_limit" and self.candidate_ready():
                return replace(
                    priority,
                    captain_active=stop_reason == "captain_activity",
                    captain_at=self.signal_at,
                    protected_active=stop_reason == "protected_job",
                )
            return priority

    spec = Spec(
        identity,
        "day",
        0,
        "synthetic",
        "memory during browser checking",
        "fake",
        "mock",
        (("fake", "no-model"),),
        clock.now(),
        clock.now() + timedelta(hours=2),
    )
    spec = replace(spec, approval=Approval("guard-" + identity, clock.now(), "captain", spec.binding()))
    script = sample.bundle / "scene.js"
    script.write_text(script.read_text() + "\nwhile(true){}\n")
    checker = BrowserChecker(
        host=sample.host, bundle=sample.bundle, records=records, attempt_id=identity, rung=0
    )
    services = Services(
        clock, Host(clock), FakeGateway(clock, "mock", spec.models), FakeTools(clock), checker
    )
    record = run_attempt(spec, (), services, records)
    assert record["outcome"]["kind"] == stop_reason
    assert record["outcome"]["status"] == (
        "failed" if stop_reason == "own_memory_limit" else "operational_abort"
    )
    assert record["outcome"]["counts_as_failure"] is False
    if stop_reason == "own_memory_limit":
        assert record["resources"]["peak_own_gib"] == 11
    else:
        cancellation = next(e["data"] for e in record["log"] if e["kind"] == "cancellation")
        assert cancellation["target_met"] and cancellation["seconds"] <= 2
    assert next(e["data"] for e in record["log"] if e["kind"] == "browser_cleanup")["complete"]
    assert record["written_grade"] and record["time"]["end"]


def test_browser__local_site_template__passes_without_publication(factory):
    checker = factory(0)
    shutil.rmtree(checker.bundle)
    shutil.copytree(REPO / "templates/playground/page", checker.bundle)
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result
    assert checker.last_result["status"] == "passed"


def test_browser__changed_host_bytes__readiness_refuses_before_candidate(factory):
    checker = factory(0)
    copy = checker.bundle.parent / (checker.attempt_id + "-host-copy")
    shutil.copytree(checker.host["playwright"], copy)
    (copy / "NOTICE").write_text("unapproved replacement notice")
    checker.host = dict(checker.host, playwright=str(copy))
    assert checker.setup() is False
    assert checker.last_result["findings"] == ["C1.setup_failure"]
    assert "checker host hash drift" in checker.last_result["diagnostic"]


@pytest.mark.parametrize("tamper", ["retained-file", "certificate"])
def test_browser__parent_provenance_tampered__cannot_pass_extension(factory, tamper):
    checker = factory(3)
    parent = checker.records.read(checker.parent)
    certificate = Path(parent["checker"]["private_round"])
    original = certificate.read_bytes()
    try:
        if tamper == "retained-file":
            file = checker.bundle / "parent/physics.js"
            file.write_text(file.read_text() + "\n// changed parent\n")
        else:
            certificate.write_text("{}")
        assert checker.setup()
        assert not all(checker.check().values())
        result = checker.last_result
        assert result["findings"] == ["rung3.parent_provenance"]
        assert result["checks"]["parent"]["certificateVerified"] is (tamper != "certificate")
        assert result["checks"]["parent"]["retainedVerified"] is (tamper != "retained-file")
    finally:
        certificate.write_bytes(original)


def test_browser__same_fixed_seed__reduced_screenshots_repeat(factory):
    checker = factory(2)
    assert checker.setup()
    assert all(checker.check().values())
    first = [s["sha256"] for s in checker.last_result["screenshots"]]
    assert all(checker.check().values())
    assert [s["sha256"] for s in checker.last_result["screenshots"]] == first


@pytest.mark.parametrize("rung,name", [(2, "rung2-minimal"), (3, "rung3-curved-course")])
def test_browser__valid_alternate_layout__does_not_require_fixture_only_state(factory, rung, name):
    checker = factory(rung)
    if rung == 3:
        parent = checker.bundle / "parent"
        retained = checker.bundle.parent / (checker.attempt_id + "-retained")
        shutil.move(parent, retained)
    shutil.rmtree(checker.bundle)
    shutil.copytree(FIXTURES / "known-good" / name, checker.bundle)
    if rung == 3:
        shutil.move(retained, checker.bundle / "parent")
    assert checker.setup(), checker.last_result
    assert all(checker.check().values()), checker.last_result


def test_browser__state_never_returns__candidate_timeout_is_charged_as_failure(factory):
    checker = factory(0)
    script = checker.bundle / "scene.js"
    script.write_text(
        script.read_text()
        + "\nwindow.pendingState=new Promise(()=>{});window.playgroundState=()=>window.pendingState;\n"
    )
    assert checker.setup()
    result = checker.calibrate()
    assert result["status"] == "failed"
    assert result["findings"] == ["C7.timeout"]
    assert result["completed"] and result["browser_reaped"]


TIMING = FIXTURES / "input-timing"
OLD_REPLAY = "window.playgroundTest.advance(1,true)"
NEW_REPLAY = "await page.clock.runFor(250);\n      const state=await page.evaluate(()=>{window.playgroundTest.advance(1.25,true)"


@pytest.fixture
def old_timing(tmp_path, monkeypatch):
    """The checker with the previous replay timing: 1 s of simulation, no browser time."""
    import playground.checker as checker_module

    copy = tmp_path / "checker-before-timing-fix"
    shutil.copytree(checker_module.SCRIPT.parent, copy, ignore=shutil.ignore_patterns("__pycache__", "*.py"))
    script = copy / "run.mjs"
    source = script.read_text()
    assert source.count(NEW_REPLAY) == 1, "checker no longer replays input with the new timing"
    script.write_text(source.replace(NEW_REPLAY, "const state=await page.evaluate(()=>{" + OLD_REPLAY))
    monkeypatch.setattr(checker_module, "SCRIPT", script)


def calibrate_timing_page(factory, name):
    checker = factory(0, fixture=TIMING / name)
    assert checker.setup(), checker.last_result
    return checker.calibrate()


@pytest.mark.parametrize("name", ["rung0-eased-simulation-clock", "rung0-eased-animation-frame"])
def test_browser__eased_pages_at_old_timing__fail_mouse_response(factory, old_timing, name):
    result = calibrate_timing_page(factory, name)
    assert result["status"] == "failed", result
    assert result["findings"] == ["C6.no_mouse_response"], result


@pytest.mark.parametrize("name", ["rung0-eased-simulation-clock", "rung0-eased-animation-frame"])
def test_browser__eased_pages_at_new_timing__pass_mouse_response(factory, name):
    result = calibrate_timing_page(factory, name)
    assert result["status"] == "passed", result
    assert result["findings"] == [], result


@pytest.mark.parametrize("use_old_timing", [True, False], ids=["old-timing", "new-timing"])
def test_browser__still_page__fails_mouse_response_at_both_timings(factory, request, use_old_timing):
    if use_old_timing:
        request.getfixturevalue("old_timing")
    result = calibrate_timing_page(factory, "rung0-still")
    assert result["status"] == "failed", result
    assert result["findings"] == ["C6.no_mouse_response"], result
