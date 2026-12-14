"""Safeguards exercised without requiring a local browser host."""

import json
import shutil
import time

import pytest

from playground.checker import BrowserChecker, runner_evidence
from playground.contracts import Request, Tool
from playground.sandbox import FileTools
from playground.shelf import ROOT, Shelf


def finish(tools, action):
    tools.begin(action)
    until = time.monotonic() + 5
    while time.monotonic() < until:
        result = tools.poll()
        if result is not None:
            return result
        time.sleep(0.01)
    tools.cancel()
    pytest.fail("bounded file tool did not return")


def test_checker_details__incomplete_execution_retains_diagnostic():
    checker = object.__new__(BrowserChecker)
    checker.last_result = {
        "status": "failed",
        "checks": {"C5.visible": {"passed": True}},
        "diagnostic": "candidate state unavailable",
    }

    assert checker.details() == {
        "C5.visible": {"passed": True},
        "checker.execution_complete": "candidate state unavailable",
    }


def test_checker_details__failed_check_retains_round_errors_and_diagnostic():
    checker = object.__new__(BrowserChecker)
    errors = [{"kind": "timer", "text": "advance failed"}]
    checker.last_result = {
        "status": "failed",
        "checks": {"C7.native_timers": {"passed": False}},
        "errors": errors,
        "diagnostic": "timer replay failed",
    }

    assert checker.details()["C7.native_timers"] == {
        "passed": False,
        "errors": errors,
        "diagnostic": "timer replay failed",
    }


def test_shelf__approved_bytes__only_eight_compact_instructions_and_pinned_three():
    shelf = Shelf()
    assert len(shelf.hashes()) == 8
    assert len(shelf.instructions()) < 12000
    assert set((ROOT / "three").iterdir()) == {
        ROOT / "three" / n for n in ("three.module.min.js", "three.core.min.js", "LICENSE", "package.json")
    }
    assert json.loads((ROOT / "three/package.json").read_text())["version"] == "0.180.0"
    assert "Copyright © 2010-2025 three.js authors" in (ROOT / "three/LICENSE").read_text()
    assert "MengTo" in (ROOT / "ATTRIBUTION.md").read_text()


def test_shelf__drift_or_rewritten_manifest__never_reaches_builder(tmp_path):
    root = tmp_path / "shelf"
    shutil.copytree(ROOT, root)
    shelf = Shelf(root)
    skill = root / "skills/threejs/SKILL.md"
    skill.write_text("unapproved replacement")
    with pytest.raises(ValueError, match="drift"):
        shelf.instructions()
    lock = json.loads((root / "manifest.json").read_text())
    import hashlib

    lock["files"]["skills/threejs/SKILL.md"] = hashlib.sha256(skill.read_bytes()).hexdigest()
    (root / "manifest.json").write_text(json.dumps(lock))
    with pytest.raises(ValueError, match="unapproved shelf manifest"):
        Shelf(root)


def test_file_tools__shelf__readable_but_every_write_or_management_route_denied(tmp_path):
    shutil.copytree(ROOT, tmp_path / "readonly-shelf")
    shelf = Shelf(tmp_path / "readonly-shelf")
    tools = FileTools(tmp_path / "attempt", shelf=shelf)
    assert tools.setup()
    assert "threejs" in finish(tools, Tool("read", ".shelf/skills/threejs/SKILL.md"))["content"]
    assert "three" in finish(tools, Tool("list", ".shelf"))["names"]
    assert finish(tools, Tool("write", "page.js", "original page"))["written_bytes"] == 13
    for operation in ("write", "create", "delete", "symlink", "skills", "shell", "install"):
        with pytest.raises(ValueError):
            tools.begin(Tool(operation, ".shelf/skills/threejs/SKILL.md", "replacement"))
    for path in (str(shelf.root / "skills/threejs/SKILL.md"), ".shelf/../../outside"):
        with pytest.raises(ValueError):
            tools.begin(Tool("read", path))
    # Bypass application validation. Seatbelt, rather than string checks or
    # owner chmod, must deny edit/create/delete/symlink against the real shelf.
    import subprocess

    target = str(shelf.root / "skills/threejs/SKILL.md")
    scripts = [
        f"open({target!r},'w').write('bad')",
        f"open({str(shelf.root / 'new')!r},'w')",
        f"__import__('os').unlink({target!r})",
        f"__import__('os').symlink('target',{str(shelf.root / 'link')!r})",
    ]
    for source in scripts:
        result = subprocess.run(
            tools._command(source), env=tools._environment(), capture_output=True, timeout=5
        )
        assert result.returncode != 0
        assert b"Operation not permitted" in result.stderr or b"PermissionError" in result.stderr
    shelf.verify()


@pytest.mark.parametrize("defect", ["trace", "reply", "elapsed", "count", "power", "memory", "swap", "awake"])
def test_limits__missing_or_breached_supervisor_evidence__fails(rig, defect):
    record = rig(actions=(Request("synthetic request"), Tool("write", "file", "data")))
    assert runner_evidence(record)["passed"]
    resources = record["resources"]
    if defect == "trace":
        resources["trace"] = []
    elif defect == "reply":
        next(e for e in record["log"] if e["kind"] == "reply")["data"]["cut_off"] = True
    elif defect == "elapsed":
        resources["elapsed_seconds"] = resources["limits"]["elapsed_seconds"]
    elif defect == "count":
        resources["requests"] += 1
    elif defect == "power":
        resources["trace"][-1]["mains"] = False
    elif defect == "memory":
        resources["trace"][-1]["own_gib"] = 11
    elif defect == "awake":
        resources["trace"][0]["awake_seconds"] = 0
    elif defect == "swap":
        resources["trace"].append(dict(resources["trace"][-1], swap_gib=2))
    assert runner_evidence(record)["passed"] is False


def test_limits__healthy_swap_decrease__passes(rig):
    record = rig(actions=(Request("synthetic request"), Tool("write", "file", "data")))
    trace = record["resources"]["trace"]
    trace[0]["swap_gib"] = 1.0
    trace[-1]["swap_gib"] = 0.4
    assert runner_evidence(record)["passed"]


def test_checker__warning_measured_during_builder_load_passes(rig):
    record = rig(actions=(Request("synthetic request"),))
    request = next(e["data"] for e in record["log"] if e["kind"] == "request")
    reply = next(e["data"] for e in record["log"] if e["kind"] == "reply")
    reading = record["resources"]["trace"][-1]
    request["observed_at"], reply["observed_at"] = 10.0, 12.0
    reading["pressure"] = "warning"
    reading["at"] = request["observed_at"] - 0.1
    reading["pressure_at"] = (request["observed_at"] + reply["observed_at"]) / 2
    assert runner_evidence(record)["passed"]
    reading["pressure_at"] = request["observed_at"] - 0.01
    assert runner_evidence(record)["passed"] is False


def test_reviewer__released_request_is_reconciled_without_refunding_request(rig):
    record = rig()
    now = record["time"]["start"]
    stamp = {"time": now, "elapsed_seconds": 0}
    record["log"] += [
        {"kind": "request", "data": {"id": "reviewer:1", "role": "reviewer"}, **stamp},
        {"kind": "request_released", "data": {"request_id": "reviewer:1", "request_ack": True}, **stamp},
    ]
    record["resources"]["requests"] += 1
    assert runner_evidence(record)["passed"]
    assert record["resources"]["requests"] == 1


def test_reviewer__cutoff_reply_does_not_fail_checker_evidence(rig):
    record = rig()
    now = record["time"]["start"]
    record["log"] += [
        {
            "kind": "request",
            "data": {"id": "reviewer:1", "role": "reviewer"},
            "time": now,
            "elapsed_seconds": 0,
        },
        {
            "kind": "reply",
            "data": {"request_id": "reviewer:1", "cut_off": True, "tokens": 1},
            "time": now,
            "elapsed_seconds": 0,
        },
    ]
    record["resources"]["requests"] += 1
    assert runner_evidence(record)["passed"]


def test_reviewer__deadline_reply_does_not_fail_checker_evidence(rig):
    from datetime import datetime, timedelta

    record = rig(actions=(Request("valid builder request"),))
    start = datetime.fromisoformat(record["time"]["start"]["utc"])
    deadline = start + timedelta(seconds=record["resources"]["limits"]["request_seconds"])
    record["log"] += [
        {
            "kind": "request",
            "data": {"id": "reviewer:late", "role": "reviewer"},
            "time": record["time"]["start"],
            "elapsed_seconds": 0,
        },
        {
            "kind": "reply",
            "data": {"request_id": "reviewer:late", "cut_off": True, "tokens": 10_000},
            "time": {"utc": deadline.isoformat()},
            "elapsed_seconds": record["resources"]["limits"]["request_seconds"],
        },
        {
            "kind": "request_released",
            "data": {"request_id": "reviewer:late", "request_ack": True},
            "time": {"utc": deadline.isoformat()},
            "elapsed_seconds": record["resources"]["limits"]["request_seconds"],
        },
    ]
    record["resources"]["requests"] += 1
    assert runner_evidence(record)["passed"]


def test_browser_checker__reviewer_cutoff_is_not_a_page_cutoff(tmp_path):
    events = [
        {"kind": "request", "data": {"id": "reviewer:1", "role": "reviewer"}},
        {"kind": "reply", "data": {"request_id": "reviewer:1", "cut_off": True}},
    ]
    checker = BrowserChecker(
        host={"node": "node"},
        bundle=tmp_path / "candidate",
        records=type("RecordsView", (), {"read": lambda self, attempt_id: {"log": events}})(),
        attempt_id="reviewer-cutoff",
        rung=1,
    )
    checker.ready = True
    received = []
    checker._run = lambda **kwargs: (
        received.append(kwargs)
        or {
            "status": "passed",
            "checks": {"C1": {"passed": True}},
        }
    )
    assert checker.check()["checker_complete"] is True
    assert received == [{"cut_off": False}]


def test_checker__no_host__setup_failure_not_pass_or_failure_charge(rig, tmp_path):
    record = rig(checker_setup=False)
    checker = BrowserChecker(
        host={"node": "/no-such-node"},
        bundle=tmp_path / "candidate",
        records=rig.store,
        attempt_id="fixture",
        rung=0,
    )
    assert checker.setup() is False
    assert checker.last_result["status"] == "setup_failure"
    assert record["outcome"]["counts_as_failure"] is False
    assert checker.last_result["screenshots"] == []


def test_practice_report__real_runner_trials__missing_trial_cannot_pass(rig):
    from playground.checker.practice import practice_report

    cases = {
        "timeout": {"actions": (Request("stall"),), "modes": ("stall",)},
        "cutoff": {"actions": (Request("cutoff"),), "modes": ("cutoff",)},
        "memory": {
            "actions": (Request("memory"),),
            "modes": ("stall",),
            "memory": ((2, {"free_gib": 3, "cause": "attempt"}),),
        },
        "captain": {
            "actions": (Request("yield"),),
            "modes": ("stall",),
            "priority": ((0.5, {"captain_active": True}),),
        },
        "protected": {
            "actions": (Request("preempt"),),
            "modes": ("stall",),
            "priority": ((0.5, {"protected_active": True}),),
        },
        "checker": {"checks": {"deliberate_failure": False}},
        "crash": {"actions": (Request("crash"),), "modes": ("crash",)},
        "setup": {"checker_setup": False},
    }
    trials = {}
    for name, options in cases.items():
        record = rig(rung=0, attempt_id=name, **options)
        assert record["time"]["end"] and record["written_grade"]
        trials[name] = name
    # This parser fixture stands for the independently tested browser-result
    # protocol. It cannot authorize scored admission; the report says so.
    browser = rig.store.root / "browser-fixture.json"
    browser.write_text(
        json.dumps(
            {
                "status": "passed",
                "checks": {c: {"passed": True} for c in ("C1", "C5", "C6", "C7", "C8")},
                "resources": {"peakToolGiB": 1.25, "trace": [{"toolGiB": 1.25}]},
            }
        )
    )
    report = practice_report(rig.store, trials, browser, rig.store.root / "morning.json")
    assert report["passed"] is True
    assert all(row["outcome"]["counts_as_failure"] is False for row in report["trials"])
    assert report["measured_browser_resources"]["peakToolGiB"] == 1.25
    incomplete = dict(trials)
    incomplete.pop("setup")
    assert (
        practice_report(rig.store, incomplete, browser, rig.store.root / "incomplete.json")["passed"] is False
    )


def test_browser_guardian__controller_already_dead__never_executes_browser(tmp_path):
    import os
    import subprocess

    from playground.checker import SCRIPT

    receipt = tmp_path / "owned-browser.json"
    result = subprocess.run(
        [str(SCRIPT.with_name("browser-launch"))],
        env={
            "PATH": os.environ["PATH"],
            "PLAYGROUND_BROWSER_PARENT": "0",
            "PLAYGROUND_BROWSER_RECEIPT": str(receipt),
            "PLAYGROUND_BROWSER_TOKEN": "a" * 64,
            "PLAYGROUND_BROWSER": "/usr/bin/false",
        },
        capture_output=True,
        timeout=3,
    )
    assert result.returncode == 1
    assert not receipt.exists()


def test_browser_cleanup__foreign_or_corrupt_receipt__never_kills_foreign_process(tmp_path):
    import subprocess
    import sys

    from playground.checker import cleanup_browser

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True
    )
    try:
        receipt = tmp_path / "owned-browser.json"
        receipt.write_text(json.dumps({"pid": unrelated.pid, "token": "a" * 64}))
        assert cleanup_browser(receipt) is False
        assert unrelated.poll() is None
        receipt.write_text("{")
        assert cleanup_browser(receipt) is False
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait(timeout=2)
