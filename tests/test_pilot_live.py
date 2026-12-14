"""The pilot's live boundaries, against stand-ins only.

A fake Hermes Runs API serves the builder through a fake Ollama, and both share
one loaded-model list, so a test can see two models loaded at once. Fake
Nightshift admission, a fake page checker and a fixed night clock replace the
rest. No real Hermes, Ollama, model, browser or Nightshift call is made.
"""

from __future__ import annotations

import functools
import json
import multiprocessing
import os
import shlex
import stat
import sys
import threading
import time
import tomllib
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from playground.__main__ import main as cli
from playground.__main__ import parser
from playground.contracts import Priority, Reading
from playground.fakes import FakeFileChecker, FakeTools
from playground.gates import EASTERN, Stop
from playground.live_host import LiveClock
from playground.model_swap import ModelSwap
from playground.nightshift import OWNERS, ProtectedJob, ScheduleState
from playground.pascal.activity import Activity, Monitor, PriorityHost
from playground.pascal.builders import select_builder_profile
from playground.pascal.gateway import HermesGateway
from playground.pascal.profile import Profile
from playground.pilot import ARM_SECONDS, JOB_CAP_MINUTES, Environment, arm_spec
from playground.private_gateway import PrivateGatewayError
from playground.records import Records
from playground.reviewer_ollama import OllamaReviewer
from playground.transport import policy

REPO = Path(__file__).resolve().parents[1]
PROFILE = REPO / "tests/fixtures/pascal-profile"
BUILDER = "qwen3.8:27b-dflash2-nvfp4-64k"
REVIEWER = "qwen3.5:9b-nvfp4-64k"
VERSION = "0.40.16"
REFERENCE = "captain: yes (untrained three-arm diagnostician pilot; swap each round)"
PAGE = {"index.html": "<html></html>", "style.css": "body{}", "scene.js": "draw()"}
RULES = {
    "C1.files": lambda files: all(name in files for name in PAGE),
    "C6.mouse": lambda files: "pointer" in files.get("scene.js", ""),
}
PRESSURE = multiprocessing.get_context("fork").Value("i", 1)  # shared with the forked worker
PRESSURE_NAMES = {1: "normal", 2: "warning", 4: "critical"}
COACH = "DIAGNOSIS: The page ignores the mouse.\nNEXT STEP: Add a pointer handler that moves the scene.\n"


class Lab:
    """Shared state of the fake Ollama and the fake Hermes that serves through it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.resident = set()
        self.overlap = []
        self.chats = []
        self.generates = []
        self.runs = {}
        self.version = VERSION
        self.ignore_unload = False
        self.linger_reviewer = False
        self.reviewer_delay = 0
        self.unload_on_run_end = False
        self.hold = None  # (seconds, pressure while held, pressure after): the first run answers late
        self.run_error = None  # Hermes's own error text; every new run ends failed with it
        self.slow_status_reads = 0  # the next N run-status reads answer after the client's 250 ms timeout

    def load(self, model):
        with self.lock:
            self.resident.add(model)
            if len(self.resident) > 1:
                self.overlap.append(sorted(self.resident))

    def builder_reply(self, prompt):
        files = dict(PAGE)
        if "Next step: Add a pointer" in prompt or "failed checks: C6.mouse" in prompt:
            files["scene.js"] = "draw() pointer"
        return json.dumps({"write": files})


def handler(lab, kind):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def send(self, value, code=200):
            data = json.dumps(value).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def body(self):
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")

        def do_GET(self):
            if kind == "ollama":
                if self.path == "/api/version":
                    return self.send({"version": lab.version})
                if self.path == "/api/tags":
                    return self.send(
                        {
                            "models": [
                                {"name": BUILDER, "digest": "b" * 64},
                                {"name": REVIEWER, "digest": "9" * 64},
                            ]
                        }
                    )
                if self.path == "/api/ps":
                    with lab.lock:
                        return self.send({"models": [{"name": m, "model": m} for m in sorted(lab.resident)]})
                return self.send({"error": "not found"}, 404)
            assert self.headers.get("Authorization") == "Bearer fake-key"
            prefix = "/p/playground/v1"
            if self.path == prefix + "/capabilities":
                return self.send(
                    {
                        "platform": "hermes-agent",
                        "features": {"run_submission": True, "run_status": True, "run_stop": True},
                    }
                )
            if self.path == prefix + "/toolsets":
                return self.send({"data": [{"enabled": False, "tools": []}]})
            if self.path == prefix + "/skills":
                return self.send({"data": [{"name": "playground-safety"}]})
            if self.path.startswith(prefix + "/runs/"):
                with lab.lock:
                    run = lab.runs.get(self.path.rsplit("/", 1)[1])
                    slow = lab.slow_status_reads > 0
                    lab.slow_status_reads -= slow
                if slow:
                    time.sleep(0.4)
                try:
                    return self.send(run) if run else self.send({"error": "not found"}, 404)
                except OSError:  # the client gave up on a slow answer
                    return
            return self.send({"error": "not found"}, 404)

        def do_POST(self):
            payload = self.body()
            if kind == "ollama":
                if self.path == "/api/generate":
                    lab.generates.append(payload)
                    model = payload["model"]
                    if payload.get("keep_alive") == 0:
                        if not lab.ignore_unload:
                            with lab.lock:
                                lab.resident.discard(model)
                        return self.send({"model": model, "done": True, "done_reason": "unload"})
                    lab.load(model)
                    return self.send({"model": model, "done": True, "done_reason": "load"})
                if self.path == "/api/chat":
                    lab.chats.append(payload)
                    lab.load(payload["model"])
                    reply = {
                        "model": payload["model"],
                        "message": {"role": "assistant", "content": COACH},
                        "done": True,
                        "done_reason": "stop",
                        "eval_count": 20,
                    }
                    if payload.get("keep_alive") == 0 and not lab.linger_reviewer:
                        with lab.lock:
                            lab.resident.discard(payload["model"])
                    if lab.reviewer_delay:
                        time.sleep(lab.reviewer_delay)
                    return self.send(reply)
                return self.send({"error": "not found"}, 404)
            assert self.headers.get("Authorization") == "Bearer fake-key"
            prefix = "/p/playground/v1"
            if self.path == prefix + "/runs":
                # Hermes serves the builder through the same Ollama.
                lab.load(payload["model"])
                with lab.lock:
                    run_id = f"run_{len(lab.runs) + 1}"
                    lab.runs[run_id] = {
                        "run_id": run_id,
                        "status": "completed",
                        "output": lab.builder_reply(payload["input"]),
                        "usage": {"output_tokens": 40},
                        "runtime": {"provider": payload["provider"], "model": payload["model"]},
                    }
                    if lab.run_error:
                        lab.runs[run_id] = {"run_id": run_id, "status": "failed", "error": lab.run_error}
                    if lab.hold and len(lab.runs) == 1:
                        seconds, during, after = lab.hold
                        finished = dict(lab.runs[run_id])
                        lab.runs[run_id] = {"run_id": run_id, "status": "running"}
                        PRESSURE.value = during

                        def finish(run_id=run_id, finished=finished, after=after):
                            with lab.lock:
                                if lab.runs[run_id]["status"] == "running":
                                    lab.runs[run_id] = finished
                                    PRESSURE.value = after

                        threading.Timer(seconds, finish).start()
                    if lab.unload_on_run_end:
                        lab.resident.discard(payload["model"])
                return self.send({"run_id": run_id, "status": "started"}, 202)
            if self.path.startswith(prefix + "/runs/") and self.path.endswith("/stop"):
                with lab.lock:
                    run = lab.runs.get(self.path.split("/")[-2])
                    if run and run["status"] == "running":
                        run["status"] = "cancelled"
                return self.send({"status": "stopping"})
            return self.send({"error": "not found"}, 404)

    return Handler


class FakePrivateGateway:
    """The arm's private gateway, with the lab's fake Hermes playing the Runs API it would serve."""

    def __init__(self, lab, *, fail_start=False, released=True):
        self.lab = lab
        self.endpoint, self.api_key, self.code_sha256 = lab.hermes, "fake-key", "c" * 64
        self.fail_start, self.released, self.events = fail_start, released, []
        self.kept = self.evidence = None
        self.started = False

    def prepare(self):
        self.events.append("prepare")
        return self.code_sha256

    def start(self):
        self.events.append("start")
        if self.fail_start:
            raise PrivateGatewayError("gateway exited during startup")
        self.started = True

    def memory(self):
        return 3, 250.0

    def keep_evidence(self, folder):
        self.kept = folder

    def stop(self):
        self.events.append("stop")
        if self.kept and self.started and self.released:
            folder = self.kept
            folder.mkdir(parents=True)
            (folder / "gateway.log").write_text("gateway log")
            runs = [dict(run) for run in self.lab.runs.values()]
            (folder / "gateway-run-status.json").write_text(json.dumps(runs))
            self.evidence = {
                "folder": str(folder),
                "saved": ["gateway-run-status.json", "gateway.log"],
                "errors": [],
            }
        return {
            "released": self.released,
            "reason": "stop_requested",
            "leftover": [],
            "port_closed": self.released,
        }


@pytest.fixture
def lab():
    state = Lab()
    servers = []
    for kind in ("ollama", "hermes"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler(state, kind))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    state.ollama = f"http://127.0.0.1:{servers[0].server_port}"
    state.hermes = f"http://127.0.0.1:{servers[1].server_port}/p/playground"
    state.private = FakePrivateGateway(state)
    PRESSURE.value = 1
    try:
        yield state
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


class NightClock(LiveClock):
    def __init__(self):
        start = datetime(2026, 11, 13, 1, 0, tzinfo=EASTERN)
        self.epoch = multiprocessing.get_context("fork").Value("d", start.timestamp())

    def now(self):
        return datetime.fromtimestamp(self.epoch.value, timezone.utc).astimezone(EASTERN)


class Host:
    def __init__(self, delay=0.0):
        self.delay = delay

    def memory(self):
        at = time.monotonic()
        pressure = PRESSURE_NAMES[PRESSURE.value]
        pressure_at = time.monotonic()
        return Reading(at, 20, own_gib=1, awake_seconds=20_000, pressure=pressure, pressure_at=pressure_at)

    def priority(self):
        # A live tenant reading runs Nightshift's readers and can take longer
        # than the supervisor's 0.1 second observation bound.
        time.sleep(self.delay)
        return Priority(time.monotonic())


class Rules:
    def gather(self, job, deadline):
        return SimpleNamespace(aux_resident_gb=9, resident_total_gb=9, total_gb=48, headroom_gb=4)

    def evaluate(self, inputs):
        return SimpleNamespace(admitted=True)

    def validate(self, data, stem, ceiling):
        return data["job"]


def environment(gateway_double, priority_delay=0.0, jobs=()):
    clock = NightClock()
    made = {}

    def tools(workspace):
        made["tools"] = FakeTools(clock)
        return made["tools"]

    def browser(records, attempt_id, bundle):
        return FakeFileChecker(made["tools"], RULES)

    def schedule():
        return ScheduleState(clock.monotonic(), OWNERS, known=True, dawn_ok=True, phase="NIGHT", jobs=jobs)

    def gateway(profile, args):
        return gateway_double

    return Environment(clock, Host(priority_delay), Rules(), schedule, lambda: 30.0, browser, tools, gateway)


def private(path, text):
    path.write_text(text)
    path.chmod(0o600)
    return path


@pytest.fixture
def inputs(tmp_path):
    records = tmp_path / "records"
    records.mkdir(mode=0o700)
    brief = private(tmp_path / "brief.txt", "A page whose scene follows the mouse.")
    return SimpleNamespace(records=records, brief=brief, root=tmp_path)


def arm_argv(lab, inputs, arm, *, seed=None, version=VERSION, sha=None):
    import hashlib

    return [
        "pilot-arm",
        "--arm",
        arm,
        "--brief-file",
        str(inputs.brief),
        "--brief-sha256",
        sha or hashlib.sha256(inputs.brief.read_bytes()).hexdigest(),
        "--seed",
        seed or f"seed-{arm}",
        "--approval-reference",
        REFERENCE,
        "--ollama-version",
        version,
        "--ollama-endpoint",
        lab.ollama,
        "--records",
        str(inputs.records),
        "--nightshift-checkout",
        str(inputs.root),
        "--nightshift-config",
        str(inputs.brief),
        "--browser-config",
        str(inputs.brief),
        "--profile-source",
        str(PROFILE),
        "--hermes-checkout",
        str(inputs.root),
    ]


def run_arm(lab, inputs, arm, capsys, *, priority_delay=0.0, jobs=(), **changes):
    code = cli(arm_argv(lab, inputs, arm, **changes), environment(lab.private, priority_delay, jobs=jobs))
    summary = json.loads(capsys.readouterr().out)
    store = Records(inputs.records, REPO)
    record = store.read(summary["attempt_id"]) if summary.get("completed") else None
    return code, summary, record


def test_pilot_arm__full__builder_and_reviewer_never_loaded_together(lab, inputs, capsys):
    """Catches: the 9B request while the 27B is loaded, or the repair before the reload.

    The host's priority reading is slower than the parent's observation bound,
    so this also catches a parent guard that would stop on a slow live reading.
    """
    code, summary, record = run_arm(lab, inputs, "full", capsys, priority_delay=0.3)
    assert code == 0, summary
    assert record["outcome"]["status"] == "passed", record["outcome"]
    assert lab.overlap == []
    assert record["local_only_proof"]["mode"] == "pilot-night-live"
    rounds = record["review"]["rounds"]
    assert [r["failed"] for r in rounds] == [["C6.mouse"], []]
    assert rounds[0]["reviewer"]["status"] == "accepted"
    swap = rounds[0]["swap"]
    assert swap["status"] == "restored"
    for field in ("builder_unload_seconds", "reviewer_unload_seconds", "builder_reload_seconds"):
        assert 0 <= swap[field] < ARM_SECONDS
    (chat,) = lab.chats
    assert chat["model"] == REVIEWER and chat["keep_alive"] == 0
    assert all("images" not in message for message in chat["messages"])
    assert [(g["model"], g.get("keep_alive")) for g in lab.generates] == [(BUILDER, 0), (BUILDER, None)]
    cleanup = [e["data"] for e in record["log"] if e["kind"] == "transport_cleanup"][-1]
    assert cleanup["upstream_released"] is True and cleanup["unknown_request_ids"] == []
    assert record["resources"]["builder_peak_gib"] == 30
    assert record["model_and_profile"]["seed"] == "seed-full"
    assert dict(record["model_and_profile"]["applied"])["builder_ollama_digest"] == "b" * 64
    assert summary["rounds"][0]["swap"]["status"] == "restored"


@pytest.mark.parametrize("arm", ["single", "solo", "full"])
def test_pilot_arm__reviewer_is_unloaded_before_every_arms_builder(lab, inputs, capsys, arm):
    lab.load(REVIEWER)
    code, summary, record = run_arm(lab, inputs, arm, capsys)
    expected = "round_limit" if arm == "single" else "code_checks_passed"
    assert record["outcome"]["kind"] == expected, summary
    assert REVIEWER not in lab.resident
    assert lab.overlap == []
    checks = [e["data"] for e in record["log"] if e["kind"] == "reviewer_residency"]
    assert checks and all(item["confirmed"] for item in checks)
    assert all(item["reviewer_unload_seconds"] >= 0 for item in checks)


@pytest.mark.parametrize("arm", ["single", "solo", "full"])
def test_pilot_arm__unconfirmed_reviewer_absence_stops_before_builder(lab, inputs, capsys, monkeypatch, arm):
    import playground.pilot

    monkeypatch.setattr(playground.pilot, "ModelSwap", functools.partial(ModelSwap, unload_seconds=0.5))
    lab.load(REVIEWER)
    lab.ignore_unload = True
    _, _, record = run_arm(lab, inputs, arm, capsys)
    assert record["outcome"]["kind"] == "reviewer_unload_unconfirmed"
    assert lab.runs == {}
    assert lab.overlap == []


def test_pilot_arm__unconfirmed_reviewer_unload_blocks_the_next_arm(lab, inputs, capsys, monkeypatch):
    import playground.pilot

    monkeypatch.setattr(playground.pilot, "ModelSwap", functools.partial(ModelSwap, unload_seconds=0.5))
    lab.linger_reviewer = True
    _, _, first = run_arm(lab, inputs, "full", capsys)
    assert first["outcome"]["kind"] == "upstream_release_unproven"
    first_round = first["review"]["rounds"][0]
    reviewer_ids = {
        event["data"]["id"]
        for event in first["log"]
        if event["kind"] == "request" and event["data"].get("role") == "reviewer"
    }
    assert reviewer_ids
    assert any(
        event["kind"] == "reply"
        and event["data"].get("request_id") in reviewer_ids
        and event["data"].get("transport_complete") is True
        for event in first["log"]
    )
    assert first_round["swap"]["status"] == "reviewer_unload_unconfirmed"
    assert "reviewer_unload_seconds" not in first_round["swap"]
    cleanup = [e["data"] for e in first["log"] if e["kind"] == "transport_cleanup"][-1]
    assert cleanup["upstream_released"] is False
    prior_runs = len(lab.runs)
    _, _, second = run_arm(lab, inputs, "solo", capsys)
    assert second["outcome"]["kind"] == "upstream_release_unproven"
    assert len(lab.runs) == prior_runs


def test_pilot_arm__timed_out_reviewer_with_confirmed_unload_allows_next_arm(
    lab, inputs, capsys, monkeypatch
):
    import playground.pilot

    monkeypatch.setattr(playground.pilot, "OllamaReviewer", functools.partial(OllamaReviewer, timeout=0.1))
    lab.reviewer_delay = 0.3
    first_code, _, first = run_arm(lab, inputs, "full", capsys)
    assert first_code == 0
    assert first["review"]["rounds"][0]["reviewer"]["status"] == "request_timeout"
    assert "reviewer_unload_seconds" in first["review"]["rounds"][0]["swap"]
    cleanup = [e["data"] for e in first["log"] if e["kind"] == "transport_cleanup"][-1]
    assert cleanup["upstream_released"] is True
    second_code, _, second = run_arm(lab, inputs, "solo", capsys)
    assert second_code == 0
    assert second["outcome"]["status"] == "passed"


def test_pilot_arm__builder_not_served_by_this_ollama__setup_failure_before_reviewer(lab, inputs, capsys):
    """Catches: assuming the builder left memory when this Ollama never held it."""
    lab.unload_on_run_end = True
    code, _, record = run_arm(lab, inputs, "full", capsys)
    assert record["outcome"] == {
        **record["outcome"],
        "status": "setup_failure",
        "kind": "builder_residency_unproven",
    }
    assert lab.chats == []


def test_pilot_arm__builder_unload_ignored__setup_failure_without_reviewer_request(
    lab, inputs, capsys, monkeypatch
):
    """Catches: a 9B request after an unload that Ollama never carried out."""
    import playground.pilot

    monkeypatch.setattr(playground.pilot, "ModelSwap", functools.partial(ModelSwap, unload_seconds=1))
    lab.ignore_unload = True
    code, _, record = run_arm(lab, inputs, "full", capsys)
    assert record["outcome"]["kind"] == "builder_unload_unconfirmed"
    assert record["outcome"]["status"] == "setup_failure"
    assert lab.chats == [] and lab.overlap == []


def test_pilot_arm__solo__checker_report_repair_without_ollama_calls(lab, inputs, capsys):
    """Catches: a solo arm consulting or swapping the reviewer."""
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert code == 0, summary
    assert record["outcome"]["status"] == "passed"
    assert lab.chats == [] and lab.generates == []
    assert len(record["review"]["rounds"]) == 2
    assert record["local_only_proof"]["mode"] == "pilot-night-live"


def test_pilot_arm__single__one_round_only(lab, inputs, capsys):
    code, summary, record = run_arm(lab, inputs, "single", capsys)
    assert record["outcome"]["kind"] == "round_limit"
    assert len(record["review"]["rounds"]) == 1
    assert len(lab.runs) == 1


def test_pilot_arm__second_arm_same_night__admitted_and_kept_apart(lab, inputs, capsys):
    """Catches: the P5 one-attempt rule refusing the pilot's other arms."""
    run_arm(lab, inputs, "single", capsys)
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert code == 0, summary
    assert record["outcome"]["status"] == "passed"


def test_pilot_arm__unpinned_ollama_version__no_builder_or_model_request(lab, inputs, capsys):
    lab.version = "0.41.0"
    code, summary, _ = run_arm(lab, inputs, "full", capsys)
    assert code == 1 and summary["reason"] == "version_mismatch"
    assert lab.runs == {} and lab.chats == [] and lab.generates == []


def test_pilot_arm__changed_brief__refused_before_any_request(lab, inputs, capsys):
    """Catches: a job running a brief other than the one it was rendered for."""
    code, summary, _ = run_arm(lab, inputs, "full", capsys, sha="0" * 64)
    assert code == 1 and summary["reason"] == "brief_changed"
    assert lab.runs == {}


def test_pilot_arm__private_gateway__prepared_started_after_admission_and_stopped(lab, inputs, capsys):
    """Catches: a gateway started before admission, left running, or missing from the arm's record."""
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert code == 0, summary
    assert lab.private.events == ["prepare", "start", "stop"]
    gateway = dict(summary["gateway"])
    assert gateway.pop("evidence")["errors"] == []  # the run status and log copy, see the failed-run tests
    assert gateway == {
        "released": True,
        "reason": "stop_requested",
        "leftover": [],
        "port_closed": True,
        "code_sha256": "c" * 64,
        "memory_mib_at_start": 250.0,
        "memory_mib_at_stop": 250.0,
    }
    applied = [tuple(pair) for pair in record["model_and_profile"]["applied"]]
    assert ("hermes_code_sha256", "c" * 64) in applied


def test_pilot_arm__not_admitted__gateway_never_started_and_still_cleaned(lab, inputs, capsys):
    """Catches: an arm that Nightshift refuses still launching a gateway, or leaving its folder behind."""
    job = ProtectedJob("perian", "brain-sync", active=False, starts_in_seconds=5.0)
    code, summary, _ = run_arm(lab, inputs, "full", capsys, jobs=(job,))
    assert code == 1 and summary["reason"] == "not_admitted"
    assert lab.private.events == ["prepare", "stop"]
    assert lab.private.kept is None


def test_pilot_arm__gateway_will_not_start__recorded_and_no_run_made(lab, inputs, capsys):
    """Catches: the pre-fix failure (no gateway to call) reported as a builder error, or a run sent anyway."""
    lab.private.fail_start = True
    code, summary, _ = run_arm(lab, inputs, "solo", capsys)
    assert code == 1 and summary["reason"] == "gateway_start_error"
    assert "exited during startup" in summary["error"]
    assert lab.private.events == ["prepare", "start", "stop"]
    assert lab.runs == {}


def test_pilot_arm__gateway_not_proven_stopped__exit_status_fails_the_arm(lab, inputs, capsys):
    """Catches: an arm that reports success while its gateway may still be running."""
    lab.private.released = False
    code, summary, _ = run_arm(lab, inputs, "solo", capsys)
    assert code == 1 and summary["completed"] is True and summary["gateway"]["released"] is False


def test_pilot_arm__attempt_raises__gateway_still_stopped(lab, inputs, capsys, monkeypatch):
    """Catches: an error inside the attempt skipping the gateway's cleanup."""

    def explode(*_):
        raise RuntimeError("attempt crashed")

    monkeypatch.setattr("playground.pilot.run_attempt", explode)
    with pytest.raises(RuntimeError, match="attempt crashed"):
        run_arm(lab, inputs, "solo", capsys)
    assert lab.private.events == ["prepare", "start", "stop"]


def test_pilot_arm__protected_job_refusal__names_blocking_entry(lab, inputs, capsys):
    """Catches: a protected_job refusal record that omits which schedule entry blocked admission."""
    job = ProtectedJob("perian", "brain-sync", active=False, starts_in_seconds=5.0)
    code, summary, _ = run_arm(lab, inputs, "full", capsys, jobs=(job,))
    assert code == 1
    assert summary["reason"] == "not_admitted"
    assert summary["error"] == "protected_job"
    assert summary["blocking"] == [
        {"owner": "perian", "label": "brain-sync", "active": False, "starts_in_seconds": 5.0}
    ]
    written = json.loads(Path(summary["written_to"]).read_text())
    assert written["reason"] == "not_admitted"
    assert written["error"] == "protected_job"
    assert written["blocking"] == summary["blocking"]
    assert lab.runs == {} and lab.chats == [] and lab.generates == []


# Transport policy --------------------------------------------------------------------------------


def policy_rig(lab, arm, *, reviewer_model=REVIEWER, swap=True, repair=True):
    activity = Activity()
    builder = select_builder_profile(Profile(PROFILE), "dflash2-27b")
    gateway = HermesGateway(builder, activity, lab.hermes, "fake-key")
    reviewer = OllamaReviewer(lab.ollama, reviewer_model, "9" * 64)
    clock = NightClock()
    spec = arm_spec(
        attempt_id="policy",
        arm=arm,
        brief="brief",
        theme="pilot",
        seed="seed",
        reference=REFERENCE,
        now=clock.now(),
        dawn=clock.next_civil("06:00"),
        builder=gateway,
        reviewer=reviewer,
        settings={},
    )
    if not repair:
        spec = replace(spec, review=replace(spec.review, repair_rounds=None))

    class LiveTenant:
        peak_gib = 30

        def admits_live(self, candidate):
            return candidate.binding() == spec.binding()

    services = SimpleNamespace(
        gateway=gateway,
        host=PriorityHost(LiveTenant(), activity),
        activity_monitor=Monitor(activity),
        reviewer=reviewer,
        swap=ModelSwap(lab.ollama, BUILDER, reviewer_model) if swap else None,
    )
    return services, spec


@pytest.mark.parametrize("arm", ["single", "solo", "full"])
def test_policy__exact_pilot_services__admitted(lab, arm):
    services, spec = policy_rig(lab, arm)
    assert policy(services, spec)["mode"] == "pilot-night-live"


def test_policy__full_arm_without_swap__refused(lab):
    """Catches: a full arm that would load the 9B beside the 27B."""
    services, spec = policy_rig(lab, "full", swap=False)
    with pytest.raises(Stop, match="pilot_live_forbidden"):
        policy(services, spec)


@pytest.mark.parametrize("arm", ["single", "solo"])
def test_policy__builder_only_arm_without_residency_check__refused(lab, arm):
    services, spec = policy_rig(lab, arm, swap=False)
    with pytest.raises(Stop, match="pilot_live_forbidden"):
        policy(services, spec)


def test_policy__other_reviewer_identity__refused(lab):
    """Catches: the pilot's full arm accepting a reviewer other than the exact 9B."""
    services, spec = policy_rig(lab, "full", reviewer_model="qwen3.6-35b-a3b:latest")
    with pytest.raises(Stop, match="pilot_live_forbidden"):
        policy(services, spec)


def test_policy__reviewer_in_solo_arm__refused(lab):
    services, spec = policy_rig(lab, "solo")
    services.reviewer = OllamaReviewer(lab.ollama, "qwen3.6-35b-a3b:latest", "9" * 64)
    with pytest.raises(Stop, match="pilot_live_forbidden"):
        policy(services, spec)


def test_policy__9b_outside_the_pilot__refused(lab):
    """Catches: the 9B identity enabling live open-ended review or a calibration night."""
    services, spec = policy_rig(lab, "full", repair=False)
    services.swap = None
    with pytest.raises(Stop, match="p1_live_gateway_forbidden|p4r_live_reviewer_forbidden"):
        policy(services, spec)


# Model swap adapter ------------------------------------------------------------------------------


def test_model_swap__release_confirm_reload__timed_and_exact(lab):
    swap = ModelSwap(lab.ollama, BUILDER, REVIEWER)
    lab.load(BUILDER)
    released = swap.release_builder(30)
    assert released["builder_resident_before_unload"] is True
    assert BUILDER not in lab.resident
    assert swap.confirm_reviewer_released(30)["reviewer_unload_seconds"] >= 0
    assert swap.reload_builder(30)["builder_reload_seconds"] >= 0
    assert lab.resident == {BUILDER}
    assert lab.generates == [{"model": BUILDER, "keep_alive": 0}, {"model": BUILDER}]


def test_model_swap__builder_preflight_unloads_a_resident_reviewer(lab):
    swap = ModelSwap(lab.ollama, BUILDER, REVIEWER)
    lab.load(REVIEWER)
    result = swap.ensure_reviewer_absent(10)
    assert REVIEWER not in lab.resident
    assert result["reviewer_unload_seconds"] >= 0
    assert lab.generates == [{"model": REVIEWER, "keep_alive": 0}]


def test_model_swap__ignored_unload__bounded_by_the_remaining_budget(lab):
    """Catches: waiting past the attempt's time for an unload that never happens."""
    lab.load(BUILDER)
    lab.ignore_unload = True
    swap = ModelSwap(lab.ollama, BUILDER, REVIEWER)
    started = time.monotonic()
    with pytest.raises(Stop, match="builder_unload_unconfirmed"):
        swap.release_builder(0.6)
    assert time.monotonic() - started < 1.5


def test_model_swap__lingering_reviewer__unconfirmed(lab):
    lab.load(REVIEWER)
    swap = ModelSwap(lab.ollama, BUILDER, REVIEWER)
    with pytest.raises(Stop, match="reviewer_unload_unconfirmed"):
        swap.confirm_reviewer_released(0.6)


def test_model_swap__non_loopback_or_same_models__refused():
    with pytest.raises(ValueError, match="loopback"):
        ModelSwap("http://10.0.0.2:11434", BUILDER, REVIEWER)
    with pytest.raises(ValueError, match="two different"):
        ModelSwap("http://127.0.0.1:11434", BUILDER, BUILDER)


# Job rendering and submission --------------------------------------------------------------------


def jobs_argv(inputs, *extra):
    return [
        "pilot-jobs",
        "--brief-file",
        str(inputs.brief),
        "--task",
        "Mouse Scene",
        "--approval-reference",
        REFERENCE,
        "--ollama-version",
        VERSION,
        "--records",
        str(inputs.records),
        *extra,
    ]


def test_pilot_jobs__three_arms_same_budget_models_and_peak(inputs, capsys, monkeypatch):
    """Catches: arms with unequal budgets, a full arm missing its reviewer, or shared seeds."""
    monkeypatch.setenv("PLAYGROUND_RECORDS", str(inputs.root / "different-records"))
    assert cli(jobs_argv(inputs)) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["submitted"] is False
    jobs = {item["arm"]: item for item in output["jobs"]}
    assert set(jobs) == {"single", "solo", "full"}
    for arm, item in jobs.items():
        path = Path(item["file"])
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        job = tomllib.loads(path.read_text())["job"]
        assert job == item["job"]
        assert job["id"] == f"pilot-mouse-scene-{arm}"
        assert (job["duration_cap_min"], job["estimate_min"], job["peak_gb"]) == (
            JOB_CAP_MINUTES,
            ARM_SECONDS // 60,
            30,
        )
        assert job["priority"] == "playground" and job["on_preempt"] == "kill-safe"
        assert job["models"] == ([BUILDER, REVIEWER] if arm == "full" else [BUILDER])
        shell = job["command"][2]
        assert job["command"][:2] == ["/bin/zsh", "-lc"]
        argv = shlex.split(shell.split(" && exec ", 1)[1])
        assert Path(argv[0]).is_absolute()
        assert argv[:3] == [sys.executable, "-m", "playground"]
        args = parser().parse_args(argv[3:])
        assert args.arm == arm and args.seed == item["seed"]
        assert args.records == inputs.records
        assert args.approval_reference == REFERENCE and args.ollama_version == VERSION
        copy = Path(args.brief_file)
        assert copy.read_text() == inputs.brief.read_text()
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert len({item["seed"] for item in jobs.values()}) == 3


def test_pilot_jobs__submit__each_job_through_nightshift_submit(inputs, capsys):
    checkout = inputs.root / "nightshift"
    checkout.mkdir()
    config = checkout / "nightshift.toml"
    config.write_text("[nightshift]\n")
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs["cwd"], Path(command[3]).read_text()))
        return SimpleNamespace(returncode=0, stdout="queued\n", stderr="")

    argv = jobs_argv(
        inputs, "--submit", "--nightshift-checkout", str(checkout), "--nightshift-config", str(config)
    )
    assert cli(argv, runner=runner) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["submitted"] is True and output["nightshift"] == ["queued\n"] * 3
    assert [c[0][:3] for c in calls] == [["python3", "-m", "nightshift.submit"]] * 3
    assert all(c[0][4:] == ["--config", str(config.resolve())] and c[1] == checkout.resolve() for c in calls)
    assert [tomllib.loads(c[2])["job"]["id"] for c in calls] == [
        "pilot-mouse-scene-single",
        "pilot-mouse-scene-solo",
        "pilot-mouse-scene-full",
    ]


def test_pilot_jobs__nightshift_rejection__reported(inputs, capsys):
    checkout = inputs.root / "nightshift"
    checkout.mkdir()
    config = checkout / "nightshift.toml"
    config.write_text("[nightshift]\n")

    def runner(command, **kwargs):
        return SimpleNamespace(returncode=2, stdout="", stderr="peak above ceiling")

    argv = jobs_argv(
        inputs, "--submit", "--nightshift-checkout", str(checkout), "--nightshift-config", str(config)
    )
    with pytest.raises(RuntimeError, match="peak above ceiling"):
        cli(argv, runner=runner)


def test_pilot_jobs__shared_brief_file__refused(inputs):
    os.chmod(inputs.brief, 0o644)
    with pytest.raises(ValueError, match="private"):
        cli(jobs_argv(inputs))


# Settings file -----------------------------------------------------------------------------------

SETTINGS = {
    "PLAYGROUND_REPO": str(REPO),
    "PLAYGROUND_RECORDS": "/srv/pg/records",
    "PLAYGROUND_NIGHTSHIFT_CHECKOUT": "/srv/pg/nightshift",
    "PLAYGROUND_NIGHTSHIFT_CONFIG": "/srv/pg/nightshift.toml",
    "PLAYGROUND_BROWSER_CONFIG": "/srv/pg/browser.json",
    "PLAYGROUND_PROFILE_SOURCE": "/srv/pg/profile",
    "PLAYGROUND_HERMES_CHECKOUT": "/srv/pg/hermes-agent",
}


def settings_file(inputs, settings=None, *, extra="", mode=0o600, name="env"):
    settings = SETTINGS if settings is None else settings
    lines = ["# Playground settings, no secrets", "", *(f"{k}={v}" for k, v in settings.items())]
    path = inputs.root / name
    path.write_text("\n".join(lines) + "\n" + extra)
    path.chmod(mode)
    return path


def job_shell(output, arm="single"):
    return next(i for i in output["jobs"] if i["arm"] == arm)["job"]["command"][2]


def test_pilot_jobs__env_file__command_loads_the_file_before_the_repo_change(inputs, capsys):
    """Catches: a job that changes into the repo before its settings exist, or one that omits the file."""
    env = settings_file(inputs)
    assert cli(jobs_argv(inputs, "--env-file", str(env))) == 0
    output = json.loads(capsys.readouterr().out)
    for item in output["jobs"]:
        command = item["job"]["command"]
        assert command[:2] == ["/bin/zsh", "-lc"]
        shell = command[2]
        assert shell.index(shlex.quote(str(env))) < shell.index("cd ")
        assert f" && exec {shlex.quote(sys.executable)} -m playground pilot-arm " in shell
        assert "eval" not in shell and "source" not in shell and ". " not in shell.split("&&")[0]
        assert tomllib.loads(Path(item["file"]).read_text())["job"] == item["job"]


def test_pilot_jobs__without_env_file__uses_an_absolute_interpreter(inputs, capsys):
    """Catches: a job command that resolves Python from the login shell's PATH."""
    assert cli(jobs_argv(inputs)) == 0
    for item in json.loads(capsys.readouterr().out)["jobs"]:
        assert item["job"]["command"][2].startswith(
            f'cd "$PLAYGROUND_REPO" && exec {shlex.quote(sys.executable)} -m playground '
        )


def test_pilot_jobs__preserves_symlinked_interpreter_path(inputs, capsys, monkeypatch):
    interpreter = inputs.root / "python"
    interpreter.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "executable", str(interpreter))

    assert cli(jobs_argv(inputs)) == 0
    for item in json.loads(capsys.readouterr().out)["jobs"]:
        argv = shlex.split(item["job"]["command"][2].split(" && exec ", 1)[1])
        assert argv[0] == str(interpreter)


def test_pilot_jobs__rejects_nonabsolute_interpreter(inputs, monkeypatch):
    monkeypatch.setattr(sys, "executable", "python3")
    with pytest.raises(ValueError, match="absolute path"):
        cli(jobs_argv(inputs))
    assert not (inputs.records / "pilot-jobs").exists()


def test_pilot_jobs__rejects_nonexecutable_interpreter(inputs, monkeypatch):
    interpreter = inputs.root / "python"
    interpreter.write_text("not executable")
    monkeypatch.setattr(sys, "executable", str(interpreter))
    with pytest.raises(ValueError, match="executable file"):
        cli(jobs_argv(inputs))
    assert not (inputs.records / "pilot-jobs").exists()


def test_pilot_jobs__rejects_interpreter_older_than_tomllib(inputs, monkeypatch):
    interpreter = inputs.root / "old-python"
    interpreter.write_text('#!/bin/sh\n[ "$1" = "-c" ] || exit 2\nprintf "(3, 10)\\n"\n')
    interpreter.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(interpreter))

    with pytest.raises(ValueError, match="Python 3.11 or newer"):
        cli(jobs_argv(inputs))
    assert not (inputs.records / "pilot-jobs").exists()


def test_pilot_jobs__env_file__stores_the_absolute_path(inputs, capsys, monkeypatch):
    env = settings_file(inputs)
    monkeypatch.chdir(inputs.root)
    assert cli(jobs_argv(inputs, "--env-file", "env")) == 0
    assert str(env) in job_shell(json.loads(capsys.readouterr().out))


def test_pilot_jobs__generated_prefix__empty_environment_sees_all_seven_settings(inputs, capsys):
    """Catches: a loader that needs the login environment, drops a setting, or runs file content."""
    import subprocess

    marker = inputs.root / "ran"
    env = settings_file(inputs, extra=f"touch {marker}\nPLAYGROUND_REPO_EXTRA=x\nX=$(touch {marker})\n")
    # Lines the loader must not accept are rejected up front; test the loader on a file that
    # gained them after generation by writing them in once the job exists.
    clean = settings_file(inputs, name="clean")
    assert cli(jobs_argv(inputs, "--env-file", str(clean))) == 0
    shell = job_shell(json.loads(capsys.readouterr().out))
    prefix = shell.split(" && cd ", 1)[0]
    tampered = Path(clean)
    tampered.write_text(env.read_text())
    probe = prefix + " && " + " ".join(f'printf "%s\\n" "${k}";' for k in SETTINGS)
    result = subprocess.run(
        ["/bin/zsh", "-c", probe], env={}, capture_output=True, text=True, timeout=20, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[: len(SETTINGS)] == list(SETTINGS.values())
    assert not marker.exists()


def test_pilot_jobs__generated_command__runs_with_an_empty_environment(inputs, capsys):
    """Catches: a job whose own shell cannot find the repo or pass the settings to pilot-arm."""
    import subprocess

    env = settings_file(inputs)
    assert cli(jobs_argv(inputs, "--env-file", str(env))) == 0
    shell = job_shell(json.loads(capsys.readouterr().out))
    body = shell.split(" && exec ", 1)[0] + ' && printf "%s" "$PWD" "$PLAYGROUND_HERMES_CHECKOUT"'
    result = subprocess.run(
        ["/bin/zsh", "-c", body], env={}, capture_output=True, text=True, timeout=20, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == str(REPO.resolve()) + SETTINGS["PLAYGROUND_HERMES_CHECKOUT"]


def test_pilot_jobs__missing_repo_setting__job_stops_before_exec(inputs, capsys):
    """Catches: a job that changes into the wrong directory when the file lacks the repo."""
    import subprocess

    partial = {k: v for k, v in SETTINGS.items() if k != "PLAYGROUND_REPO"}
    env = settings_file(inputs, partial)
    assert cli(jobs_argv(inputs, "--env-file", str(env))) == 0
    shell = job_shell(json.loads(capsys.readouterr().out)).replace(
        f" {shlex.quote(sys.executable)} -m playground", " echo ran #", 1
    )
    result = subprocess.run(
        ["/bin/zsh", "-c", shell], env={}, capture_output=True, text=True, timeout=20, check=False
    )
    assert result.returncode != 0 and "ran" not in result.stdout


@pytest.mark.parametrize(
    "extra, message",
    [
        ("PLAYGROUND_SECRET=abc\n", "expected KEY=VALUE"),
        ("not a setting line\n", "expected KEY=VALUE"),
        ("PLAYGROUND_RECORDS=/other\n", "set twice"),
        ("export PLAYGROUND_REPO=/x\n", "expected KEY=VALUE"),
    ],
)
def test_env_file__bad_line__refused_before_any_job_is_written(inputs, extra, message):
    env = settings_file(inputs, extra=extra)
    with pytest.raises(ValueError, match=message):
        cli(jobs_argv(inputs, "--env-file", str(env)))
    assert not (inputs.records / "pilot-jobs").exists()


@pytest.mark.parametrize(
    "value, message",
    [
        ('"/quoted/path"', "no quotes"),
        ("/path/$(touch x)'", "no quotes"),
        ("", "plain value"),
        ("relative/path", "absolute path"),
    ],
)
def test_env_file__bad_value__refused(inputs, value, message):
    env = settings_file(inputs, {**SETTINGS, "PLAYGROUND_RECORDS": value})
    with pytest.raises(ValueError, match=message):
        cli(jobs_argv(inputs, "--env-file", str(env)))


@pytest.mark.parametrize("mode", [0o666, 0o662, 0o626, 0o664])
def test_env_file__writable_by_others__refused(inputs, mode):
    """Catches: a settings file another user or group can rewrite before a night job reads it."""
    env = settings_file(inputs, mode=mode)
    with pytest.raises(ValueError, match="not be writable"):
        cli(jobs_argv(inputs, "--env-file", str(env)))


def test_env_file__group_readable_but_not_writable__accepted(inputs, capsys):
    env = settings_file(inputs, mode=0o644)
    assert cli(jobs_argv(inputs, "--env-file", str(env))) == 0


def test_env_file__symlink__refused(inputs):
    """Catches: a link that points the job at a file this check never saw."""
    real = settings_file(inputs, name="real")
    link = inputs.root / "link"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="not a link"):
        cli(jobs_argv(inputs, "--env-file", str(link)))


def test_env_file__missing_or_directory__refused(inputs):
    with pytest.raises(ValueError, match="cannot be read"):
        cli(jobs_argv(inputs, "--env-file", str(inputs.root / "absent")))
    with pytest.raises(ValueError, match="regular file"):
        cli(jobs_argv(inputs, "--env-file", str(inputs.root)))


def test_env_file__owned_by_someone_else__refused(inputs, monkeypatch):
    env = settings_file(inputs)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(env).st_uid + 1)
    with pytest.raises(ValueError, match="owned by the current user"):
        cli(jobs_argv(inputs, "--env-file", str(env)))


def test_env_file__fills_unset_options_and_flags_still_win(inputs, capsys, monkeypatch):
    """Catches: a settings file that overrides a flag, or a generator that ignores the file."""
    monkeypatch.setenv("PLAYGROUND_RECORDS", str(inputs.root / "from-environment"))
    file_records = inputs.root / "from-file"
    file_records.mkdir(mode=0o700)
    env = settings_file(inputs, {**SETTINGS, "PLAYGROUND_RECORDS": str(file_records)})
    argv = jobs_argv(inputs, "--env-file", str(env))
    flag = argv.index("--records")
    without_flag = argv[:flag] + argv[flag + 2 :]
    assert cli(without_flag) == 0
    capsys.readouterr()
    assert (file_records / "pilot-jobs").is_dir()
    assert not (inputs.root / "from-environment").exists()
    assert cli(argv) == 0  # the explicit --records flag still names the original records
    assert any((inputs.records / "pilot-jobs").iterdir())


def test_pilot_arm__rejects_env_file_option(capsys):
    with pytest.raises(SystemExit):
        cli(
            [
                "pilot-arm",
                "--arm",
                "solo",
                "--brief-file",
                "b",
                "--brief-sha256",
                "0",
                "--seed",
                "s",
                "--approval-reference",
                "r",
                "--ollama-version",
                VERSION,
                "--env-file",
                "settings",
            ]
        )
    assert "unrecognized arguments: --env-file settings" in capsys.readouterr().err


def error_events(record):
    return [e["data"] for e in record["log"] if e["kind"] == "error"]


def test_pilot_arm__status_read_times_out_once__same_run_completes_and_arm_passes(lab, inputs, capsys):
    """Catches: a healthy run failed because one 250 ms status read timed out."""
    lab.slow_status_reads = 1
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert code == 0, summary
    assert record["outcome"]["status"] == "passed", record["outcome"]
    assert error_events(record) == []
    assert lab.slow_status_reads == 0


def test_pilot_arm__two_status_timeouts__failure_keeps_the_client_exception(lab, inputs, capsys):
    """Catches: the record holding only 'RuntimeError: Hermes run failed' for a timed-out read."""
    lab.slow_status_reads = 2
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert (record["outcome"]["status"], record["outcome"]["kind"]) == ("failed", "worker_error")
    (error,) = error_events(record)
    assert error["message"] == "Hermes run failed"
    assert error["type"] == "HermesRunFailed"
    assert error["cause_type"] == "TimeoutError" and error["cause_message"] == "timed out"
    assert error["hermes_run_id"] == "run_1" and "status_read_retries" not in error
    assert "hermes_run_error" not in error


def test_pilot_arm__terminal_failed_run__error_text_and_gateway_evidence_are_recorded(lab, inputs, capsys):
    """Catches: Hermes's returned error discarded, or the gateway's run list lost before cleanup."""
    lab.run_error = "model server returned 500: context too long"
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert (record["outcome"]["status"], record["outcome"]["kind"]) == ("failed", "worker_error")  # unchanged
    (error,) = error_events(record)
    assert error["message"] == "Hermes run failed"
    assert error["hermes_run_error"] == "model server returned 500: context too long"
    assert error["hermes_run_status"] == "failed"
    assert error["cause_type"] == "HermesRunError" and error["cause_message"] == "Hermes run did not complete"
    evidence = summary["gateway"]["evidence"]
    folder = inputs.records / "pilot-gateway" / summary["attempt_id"]
    assert evidence == {
        "folder": str(folder),
        "saved": ["gateway-run-status.json", "gateway.log"],
        "errors": [],
    }
    assert (folder / "gateway.log").read_text() == "gateway log"
    assert json.loads((folder / "gateway-run-status.json").read_text())[0]["status"] == "failed"
    assert "admission" not in json.dumps(summary["gateway"])  # the stop-reason path is not touched


def memory_readings(record):
    return [e["data"] for e in record["log"] if e["kind"] == "memory"]


def test_pilot_arm__warning_pressure_while_the_builder_loads__run_continues(lab, inputs, capsys):
    """Catches: a stop for the 'warning' macOS reports while the builder model loads."""
    lab.hold = (3.0, 2, 1)  # warning from the builder request until its first reply, then normal
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert record["outcome"]["status"] == "passed", record["outcome"]
    assert any(r["pressure"] == "warning" for r in memory_readings(record))  # a sample did land in the load


def test_pilot_arm__warning_pressure_after_the_first_reply__stops(lab, inputs, capsys):
    """Catches: 'warning' staying acceptable once the builder has replied."""
    lab.hold = (2.5, 2, 2)  # warning during the load and after the first reply
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert (record["outcome"]["status"], record["outcome"]["kind"]) == ("failed", "memory_pressure")
    assert [e for e in record["log"] if e["kind"] == "reply"], "the first reply arrived before the stop"
    assert len([e for e in record["log"] if e["kind"] == "request"]) == 1  # it stops before the next request


def test_pilot_arm__critical_pressure_while_the_builder_loads__stops(lab, inputs, capsys):
    """Catches: tolerating any pressure level other than 'warning' during the load."""
    lab.hold = (4.0, 4, 1)
    code, summary, record = run_arm(lab, inputs, "solo", capsys)
    assert (record["outcome"]["status"], record["outcome"]["kind"]) == ("failed", "memory_pressure")
    assert not [e for e in record["log"] if e["kind"] == "reply"]
