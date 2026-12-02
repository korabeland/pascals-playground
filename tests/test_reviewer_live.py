"""The reviewer canary and calibration commands, against stand-ins only.

A local fake Ollama server, fake Nightshift admission, a fake browser and a
shared fake night clock replace every live boundary. No real Ollama, model,
browser or Nightshift call is made.
"""

from __future__ import annotations

import json
import importlib
import multiprocessing
import os
import select
import socket
import subprocess
import stat
import sys
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from playground.__main__ import main as cli
from playground.__main__ import parser
from playground.contracts import Priority, Reading
from playground.gates import EASTERN, Guard, Stop
from playground.live_host import LiveClock, MacHost
from playground.nightshift import OWNERS, ScheduleState
from playground.records import Records
from playground.review import CALIBRATION_FIXTURES
from playground.reviewer_live import Environment, _canary_worker

REPO = Path(__file__).resolve().parents[1]
MODEL = "qwen3.8:27b-dflash2-nvfp4-64k"
DIGEST = "d" * 64
VERSION = "0.40.16"
REFERENCE = "captain: Approve (live reviewer plan)"


class State:
    def __init__(self):
        self.version = VERSION
        self.models = [{"name": MODEL, "digest": DIGEST}]
        self.resident = False
        self.payloads = []
        self.block_first = False
        self.stops_inference = True
        self.linger = 10
        self.chat_started = threading.Event()
        self.lock = threading.Lock()
        self.finish_first_after = None


@pytest.fixture
def ollama():
    state = State()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _send(self, payload):
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            with state.lock:
                if self.path == "/api/version":
                    self._send({"version": state.version})
                elif self.path == "/api/tags":
                    self._send({"models": list(state.models)})
                elif self.path == "/api/ps":
                    self._send({"models": [{"name": MODEL, "model": MODEL}] if state.resident else []})
                else:
                    self.send_error(404)

        def do_POST(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            with state.lock:
                state.payloads.append(json.loads(data))
                first = len(state.payloads) == 1
                state.resident = True
            state.chat_started.set()
            if state.block_first and first:
                until = time.monotonic() + 10
                while time.monotonic() < until:
                    readable, _, _ = select.select([self.connection], [], [], 0.025)
                    if readable:
                        try:
                            closed = not self.connection.recv(1, socket.MSG_PEEK)
                        except OSError:
                            closed = True
                        if closed:
                            if state.stops_inference:
                                state.resident = False
                            else:
                                threading.Timer(
                                    state.linger, lambda: setattr(state, "resident", False)
                                ).start()
                            return
                return
            if first and state.finish_first_after is not None:
                time.sleep(state.finish_first_after)
            self._send(
                {
                    "model": MODEL,
                    "message": {
                        "role": "assistant",
                        "content": "DIAGNOSIS: A page defect.\nNEXT STEP: Check it.",
                    },
                    "done": True,
                    "eval_count": 24,
                }
            )
            state.resident = False

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}"
    finally:
        state.block_first = False
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


class NightClock(LiveClock):
    def __init__(self):
        start = datetime(2026, 11, 13, 3, 0, tzinfo=EASTERN)
        self.epoch = multiprocessing.get_context("fork").Value("d", start.timestamp())

    def now(self):
        return datetime.fromtimestamp(self.epoch.value, timezone.utc).astimezone(EASTERN)


class Host:
    def memory(self):
        return Reading(time.monotonic(), 20, own_gib=1, awake_seconds=20_000)

    def priority(self):
        return Priority(time.monotonic())


class Rules:
    def gather(self, job, deadline):
        return SimpleNamespace(aux_resident_gb=9, resident_total_gb=9, total_gb=48, headroom_gb=4)

    def evaluate(self, inputs):
        return SimpleNamespace(admitted=True)

    def validate(self, data, stem, ceiling):
        return data["job"]


class Browser:
    version = "p3-deterministic-v1"

    def __init__(self, records, attempt_id, bundle):
        self.records, self.attempt_id, self.bundle = records, attempt_id, Path(bundle)

    def setup(self):
        return True

    def calibrate(self, *, cut_off, timeout):
        case = json.loads((REPO / "tests/fixtures/broken" / self.bundle.name / "case.json").read_text())
        return {
            "record": str(self.records.root / "rounds" / self.bundle.name / "results.json"),
            "status": "failed",
            "checks": {"C1": {"passed": True}},
            "findings": [case["finding"]],
            "screenshots": [],
        }


def environment(schedule_changes=None):
    clock = NightClock()

    def schedule():
        state = ScheduleState(clock.monotonic(), OWNERS, known=True, dawn_ok=True, phase="NIGHT")
        if schedule_changes:
            from dataclasses import replace

            state = replace(state, **schedule_changes)
        return state

    return Environment(
        clock,
        Host(),
        Rules(),
        schedule,
        lambda: 100,
        lambda r, a, b: Browser(r, a, b),
        REPO / "tests/fixtures",
    )


def run(tmp_path, endpoint, *argv, env=None):
    base = ["--records", str(tmp_path / "records"), "--endpoint", endpoint, "--model", MODEL]
    base += ["--ollama-version", VERSION, "--approval-reference", REFERENCE]
    code = cli([argv[0], *base, *argv[1:]], env or environment())
    return code


def written(tmp_path, folder):
    files = sorted((tmp_path / "records" / folder).glob("*.json"))
    assert len(files) == 1
    return files[0], json.loads(files[0].read_text())


def test_canary__pinned_version_and_unload_after_kill__passes_with_private_record(ollama, tmp_path, capsys):
    state, endpoint = ollama
    state.block_first = True

    assert run(tmp_path, endpoint, "reviewer-canary") == 0

    path, record = written(tmp_path, "reviewer-canary")
    assert record["passed"] and record["reason"] == "release_proven"
    assert record["ollama_version"] == record["pinned_version"] == VERSION
    assert record["model"] == MODEL and record["model_digest"] == DIGEST
    assert record["seconds_from_kill_to_unload"] <= 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert len(state.payloads) == 1 and state.payloads[0]["keep_alive"] == 0
    assert state.payloads[0]["model"] == MODEL and state.payloads[0]["stream"] is False


def test_canary_worker__exits_when_its_supervisor_is_gone():
    ctx = multiprocessing.get_context("fork")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_canary_worker, args=(child, None, time.monotonic() + 10, -1))
    try:
        process.start()
        child.close()
        process.join(timeout=2)
        survived = process.is_alive()
        if survived:
            process.kill()
            process.join(timeout=2)
        assert not survived
    finally:
        parent.close()
        if process.is_alive():
            process.kill()
            process.join(timeout=2)


def test_canary__interrupt_reaps_the_owned_worker(ollama, tmp_path, monkeypatch):
    _, endpoint = ollama
    import playground.reviewer_live as live

    monkeypatch.setattr(live.OllamaReviewer, "begin", lambda *_args: None)
    monkeypatch.setattr(live.OllamaReviewer, "poll", lambda *_args: threading.Event().wait(30))
    killed = []
    kill_owned_group = live._kill_owned_group

    def track_kill(process, ready):
        killed.append(process)
        return kill_owned_group(process, ready)

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(live, "_kill_owned_group", track_kill)
    monkeypatch.setattr(live, "_reviewer_supervisor_refusal", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, endpoint, "reviewer-canary")

    remaining = [process for process in multiprocessing.active_children() if process.is_alive()]
    try:
        assert killed and not remaining
        assert all(not process.is_alive() for process in killed)
    finally:
        for process in remaining:
            process.kill()
            process.join(timeout=2)


def test_canary__model_stays_loaded_after_kill__fails(ollama, tmp_path):
    """Catches: treating a closed client connection as proof that inference stopped."""
    state, endpoint = ollama
    state.block_first = True
    state.stops_inference = False

    assert run(tmp_path, endpoint, "reviewer-canary") == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert not record["passed"] and record["reason"] == "inference_not_proven_stopped"
    assert record["seconds_from_kill_to_unload"] is None


def test_canary__other_ollama_version__refused_before_any_request(ollama, tmp_path):
    state, endpoint = ollama
    state.version = "0.41.0"

    assert run(tmp_path, endpoint, "reviewer-canary") == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "version_mismatch" and record["ollama_version"] == "0.41.0"
    assert state.payloads == []


def test_canary__request_finishes_before_cancel__is_not_a_pass(ollama, tmp_path):
    """Catches: a reply that completed on its own passing as a cancellation."""
    state, endpoint = ollama
    state.finish_first_after = 0.2

    assert run(tmp_path, endpoint, "reviewer-canary") == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "request_finished_before_cancel" and not record["passed"]


def test_canary__completion_during_final_settle_sleep_is_not_cancelled(ollama, tmp_path, monkeypatch):
    _, endpoint = ollama
    import playground.reviewer_live as live

    complete = multiprocessing.get_context("fork").Event()
    settling = [False]
    real_sleep = time.sleep

    monkeypatch.setattr(live.OllamaReviewer, "begin", lambda *_args: None)
    monkeypatch.setattr(live.OllamaReviewer, "poll", lambda *_args: complete.wait(5))

    resident_calls = 0

    def resident(_endpoint, _model, timeout=2):
        nonlocal resident_calls
        resident_calls += 1
        if resident_calls == 1:
            settling[0] = True
            return True
        return False

    def finish_during_sleep(seconds):
        if settling[0]:
            complete.set()
        real_sleep(seconds)

    monkeypatch.setattr(live, "resident", resident)
    monkeypatch.setattr(live, "SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(live.time, "sleep", finish_during_sleep)
    assert run(tmp_path, endpoint, "reviewer-canary") == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "request_finished_before_cancel" and not record["passed"]


def test_canary__late_absence_does_not_prove_release(ollama, tmp_path, monkeypatch):
    state, endpoint = ollama
    state.block_first = True
    import playground.reviewer_live as live

    timeouts = []

    def late_resident(_endpoint, _model, timeout=2):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            return True
        time.sleep(2.05)
        return False

    monkeypatch.setattr(live, "resident", late_resident)
    assert run(tmp_path, endpoint, "reviewer-canary") == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "inference_not_proven_stopped" and not record["passed"]
    assert len(timeouts) == 2 and timeouts[1] <= live.RELEASE_SECONDS


def test_canary__admission_swap_baseline_is_shared_with_supervision(ollama, tmp_path):
    state, endpoint = ollama
    state.block_first = True

    class RisingSwapHost(Host):
        def __init__(self):
            self.samples = 0

        def memory(self):
            swap = 0 if self.samples == 0 else 0.6
            self.samples += 1
            return Reading(time.monotonic(), 20, swap_gib=swap, own_gib=1, awake_seconds=20_000)

    env = environment()
    env.host = RisingSwapHost()
    assert run(tmp_path, endpoint, "reviewer-canary", env=env) == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "swap_growth" and not record["passed"]


def test_canary__captain_activity_at_admission__sends_no_request(ollama, tmp_path):
    state, endpoint = ollama

    assert run(tmp_path, endpoint, "reviewer-canary", env=environment({"captain_active": True})) == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "not_admitted" and record["stop_reason"] == "captain_priority"
    assert state.payloads == []


def test_calibrate__canary_then_six_fixtures__records_what_lab_signs_off_on(ollama, tmp_path):
    state, endpoint = ollama
    state.block_first = True

    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary") == 0

    _, summary = written(tmp_path, "reviewer-calibration")
    assert summary["completed"] and summary["reason"] == "completed"
    assert sorted(f["fixture"] for f in summary["fixtures"]) == sorted(CALIBRATION_FIXTURES)
    assert summary["auto_screen"]["of"] == 6 and summary["auto_screen"]["bar"] == 5
    assert summary["checker_version"] == "p3-deterministic-v1"
    canary = json.loads(Path(summary["canary_record"]).read_text())
    assert canary["passed"] and canary["model"] == MODEL
    # One canary request, then exactly one fresh keep_alive 0 request per fixture.
    assert len(state.payloads) == 1 + 6
    assert all(p["keep_alive"] == 0 and len(p["messages"]) == 1 for p in state.payloads)
    stored = Records(tmp_path / "records", REPO).read(summary["attempt_id"])
    assert stored["review"]["calibration"]["of"] == 6
    assert stored["review"]["arm"] == "calibration"
    assert [e["kind"] for e in stored["log"]].count("calibration_observation") == 1
    settings = dict(stored["settings"]["effective"]) if "settings" in stored else None
    assert settings is None or "canary_record_sha256" in settings


def test_calibrate__checker_driver_setup_failure_stops_before_reviewer_requests(ollama, tmp_path):
    state, endpoint = ollama
    state.block_first = True

    class BrokenDriverBrowser(Browser):
        def calibrate(self, *, cut_off, timeout):
            return {
                "record": str(self.records.root / "driver-crash.json"),
                "status": "setup_failure",
                "checks": {},
                "findings": ["setup.driver_crash"],
                "screenshots": [],
            }

    env = environment()
    env.browser = lambda records, attempt_id, bundle: BrokenDriverBrowser(records, attempt_id, bundle)
    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary", env=env) == 1

    _, summary = written(tmp_path, "reviewer-calibration")
    stored = Records(tmp_path / "records", REPO).read(summary["attempt_id"])
    assert summary["reason"] == "aborted" and not summary["completed"]
    assert stored["outcome"]["status"] == "setup_failure"
    assert len(state.payloads) == 1


def test_calibrate__failed_canary__runs_no_fixture(ollama, tmp_path):
    state, endpoint = ollama
    state.block_first = True
    state.stops_inference = False

    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary") == 1

    _, summary = written(tmp_path, "reviewer-calibration")
    assert summary["reason"] == "canary_failed" and not summary["completed"]
    assert len(state.payloads) == 1  # only the canary request


def test_calibrate__existing_canary_record__is_checked_then_reused(ollama, tmp_path):
    state, endpoint = ollama
    state.block_first = True
    assert run(tmp_path, endpoint, "reviewer-canary") == 0
    canary_path, canary = written(tmp_path, "reviewer-canary")
    state.block_first = False
    state.payloads.clear()

    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary-record", str(canary_path)) == 0
    assert len(state.payloads) == 6

    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps({**canary, "model_digest": "e" * 64}))
    state.payloads.clear()
    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary-record", str(tampered)) == 1
    assert state.payloads == []


def test_calibrate__other_ollama_version__refused_before_any_request(ollama, tmp_path):
    state, endpoint = ollama
    state.version = "0.41.0"

    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary") == 1

    _, summary = written(tmp_path, "reviewer-calibration")
    assert summary["reason"] == "version_mismatch" and state.payloads == []


def test_calibrate__protected_job_at_admission__sends_no_fixture_request(ollama, tmp_path):
    state, endpoint = ollama
    state.block_first = True
    from playground.nightshift import ProtectedJob

    env = environment({"jobs": (ProtectedJob("hermes", "cron", active=True, starts_in_seconds=30),)})

    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary", env=env) == 1

    _, summary = written(tmp_path, "reviewer-calibration")
    assert summary["reason"] == "canary_failed" and summary["canary_reason"] == "not_admitted"
    assert state.payloads == []


def test_cli__existing_commands_keep_their_shape_and_models_must_be_approved():
    top = parser()
    assert top.parse_args(["recover", "--records", "/x"]).command == "recover"
    assert top.parse_args(["score", "--records", "/x"]).command == "score"
    common = ["--ollama-version", VERSION, "--approval-reference", REFERENCE]
    with pytest.raises(SystemExit):
        top.parse_args(["reviewer-canary", "--model", "qwen3.6-35b-a3b", *common])  # untagged alias
    with pytest.raises(SystemExit):
        top.parse_args(["reviewer-calibrate", "--model", MODEL, *common])  # needs a canary choice
    args = top.parse_args(["reviewer-calibrate", "--model", MODEL, "--canary", *common])
    assert args.canary and args.model == MODEL


def test_live_environment__browser_config_is_calibration_only(tmp_path, monkeypatch):
    import playground.nightshift as nightshift
    import playground.reviewer_live as live

    modules = {
        "nightshift.lib.config": SimpleNamespace(load_config=lambda _path: object()),
        "nightshift.lib.ollama": SimpleNamespace(client_from_config=lambda _config: object()),
    }
    monkeypatch.setattr(importlib, "import_module", lambda name: modules[name])
    monkeypatch.setattr(nightshift, "NightshiftRules", lambda *_args: object())
    monkeypatch.setattr(sys, "path", list(sys.path))

    def arguments(command, browser_config=None):
        return SimpleNamespace(
            command=command,
            records=tmp_path / "records",
            nightshift_checkout=tmp_path,
            nightshift_config=tmp_path / "nightshift.toml",
            browser_config=browser_config,
        )

    canary = live.live_environment(arguments("reviewer-canary"))
    assert canary.browser is None and isinstance(canary.host, MacHost)
    with pytest.raises(SystemExit, match="browser-config"):
        live.live_environment(arguments("reviewer-calibrate"))

    browser_config = tmp_path / "browser.json"
    browser_config.write_text("{}")
    calibration = live.live_environment(arguments("reviewer-calibrate", browser_config))
    assert callable(calibration.browser) and isinstance(calibration.host, MacHost)


def test_mac_host__reads_fail_closed_and_enforces_owned_tree_cap_at_normal_pressure():
    outputs = {
        "/usr/bin/vm_stat": "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        "Pages free:  65536.\nPages inactive:  131072.\nPages speculative:  100.\nPages purgeable:  131072.\n",
        "/usr/sbin/sysctl -n vm.swapusage": "total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)",
        "/usr/sbin/sysctl -n kern.memorystatus_vm_pressure_level": "1",
        "/usr/bin/pmset -g batt": "Now drawing from 'AC Power'\n -InternalBattery-0 100%",
        "/usr/bin/pmset -g assertions": "   PreventSystemSleep            1\n",
        "/bin/ps -o rss= -p 7": " 1048576\n",
        "/bin/ps -axo pid=,ppid=,rss=": "7 1 1048576\n8 7 1048576\n9 8 2097152\n10 9 262144\n11 1 3145728\n",
    }

    def runner(argv, **_):
        key = " ".join(argv)
        if key not in outputs:
            return SimpleNamespace(returncode=1, stdout="")
        return SimpleNamespace(returncode=0, stdout=outputs[key])

    clock = NightClock()
    reading = MacHost(clock, runner, pid=7).memory()
    assert reading.pressure == "normal" and reading.mains
    assert reading.free_gib == pytest.approx(3)
    assert reading.swap_gib == 1 and reading.own_gib == 1
    assert reading.tool_gib == pytest.approx(4.25)
    with pytest.raises(Stop, match="tool_memory_limit"):
        Guard.validate_reading(
            SimpleNamespace(limits=SimpleNamespace(tool_gib=1)),
            reading,
            reading.at,
            swaps=[],
            emit=lambda *_: None,
        )
    from dataclasses import replace

    with pytest.raises(Stop, match="memory_headroom"):
        Guard.validate_reading(
            SimpleNamespace(limits=SimpleNamespace(tool_gib=1)),
            replace(reading, own_gib=0, tool_gib=0),
            reading.at,
            swaps=[],
            emit=lambda *_: None,
        )
    assert reading.awake_seconds == pytest.approx(3 * 3600, abs=1)
    outputs["/usr/bin/pmset -g assertions"] = "   PreventSystemSleep            0\n"
    assert MacHost(clock, runner, pid=7).memory().awake_seconds == 0
    del outputs["/usr/sbin/sysctl -n vm.swapusage"]
    failed = MacHost(clock, runner, pid=7).memory()
    assert failed.pressure == "unknown" and not failed.mains and failed.free_gib == 0


EXAMPLES = {
    "qwen3.6-35b-a3b:latest": REPO / "examples/nightshift/reviewer-calibration-35b.toml",
    MODEL: REPO / "examples/nightshift/reviewer-calibration-dflash2-27b.toml",
}


@pytest.mark.parametrize("model,path", EXAMPLES.items())
def test_job_examples__run_declared_command_with_recording_python(model, path, tmp_path):
    job = tomllib.loads(path.read_text())["job"]
    assert job["priority"] == "playground" and job["models"] == [model]
    assert job["project"] == "pascals-playground" and job["on_preempt"] == "kill-safe"
    assert job["peak_gb"] == 30  # What the P5 job declares and the tenant accepts.
    assert job["estimate_min"] <= job["duration_cap_min"] <= 480
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    standin = bin_dir / "python3"
    standin.write_text('#!/bin/sh\nprintf \'%s\\0\' "$@" > "$PLAYGROUND_STANDIN_ARGS"\n')
    standin.chmod(0o700)
    (tmp_path / ".zprofile").write_text('export PATH="$PLAYGROUND_REPO/bin:$PATH"\n')
    recorded_args = tmp_path / "arguments.bin"
    env = os.environ.copy()
    env.update(
        PLAYGROUND_REPO=str(tmp_path),
        PLAYGROUND_STANDIN_ARGS=str(recorded_args),
        ZDOTDIR=str(tmp_path),
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
    )
    result = subprocess.run(job["command"], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert recorded_args.read_bytes().split(b"\0")[:-1] == [
        b"-m",
        b"playground",
        b"reviewer-calibrate",
        b"--model",
        model.encode(),
        b"--canary",
        b"--ollama-version",
        b"0.40.16",
        b"--approval-reference",
        REFERENCE.encode(),
    ]


@pytest.mark.skipif(
    not os.environ.get("PLAYGROUND_NIGHTSHIFT_CHECKOUT"), reason="external Nightshift checkout opt-in"
)
@pytest.mark.parametrize("model,path", EXAMPLES.items())
def test_job_examples__accepted_by_the_real_nightshift_validator(model, path, monkeypatch):
    checkout = Path(os.environ["PLAYGROUND_NIGHTSHIFT_CHECKOUT"]).resolve(strict=True)
    monkeypatch.syspath_prepend(str(checkout))
    from importlib import import_module

    inbox = import_module("nightshift.lib.inbox")
    data = inbox.parse_file(path)
    spec = inbox.validate_submission(data, path.stem, nominal_night_min=480, ceiling_gb=35)
    assert spec["priority"] == "playground" and spec["models"] == [model]


def test_canary__too_little_night_left__refused_before_any_request(ollama, tmp_path):
    """Catches: starting inference that cannot finish before the 06:00 handback."""
    state, endpoint = ollama
    env = environment()
    env.clock.epoch.value = datetime(2026, 11, 13, 5, 55, tzinfo=EASTERN).timestamp()

    assert run(tmp_path, endpoint, "reviewer-canary", env=env) == 1

    _, record = written(tmp_path, "reviewer-canary")
    assert record["reason"] == "not_admitted" and record["stop_reason"] == "insufficient_window"
    assert state.payloads == []


@pytest.mark.browser
def test_live_calibration__real_browser_renders_all_six_fixtures_with_findings(tmp_path):
    """Catches: the production browser wiring failing to observe a broken fixture (no model involved)."""
    config = os.environ.get("PLAYGROUND_BROWSER_CONFIG")
    if not config:
        pytest.skip("requires approved local browser host: set PLAYGROUND_BROWSER_CONFIG")
    from playground.review import calibration_cases, p3_observe
    from playground.reviewer_live import browser_factory

    from playground.contracts import Limits, Spec

    records = Records(tmp_path / "records", REPO)
    factory = browser_factory(json.loads(Path(config).read_text()))
    now = datetime(2026, 11, 5, 16, tzinfo=timezone.utc)
    spec = Spec(
        "browser-wiring",
        "day",
        0,
        "synthetic fixture",
        "approved fixture calibration",
        "fake-profile",
        "synthetic",
        (("fake", "no-model"),),
        now,
        now + timedelta(hours=2),
        Limits(),
    )
    # The checker reads the attempt's own record for runner evidence, as it does in a real night.
    records.start(spec, now)
    records.event(spec.attempt_id, "memory", vars(Reading(0, 32, own_gib=0.1, tool_gib=0.1)), now, 0)

    def make_checker(bundle):
        checker = factory(records, spec.attempt_id, bundle)
        assert checker.setup()
        return checker

    cases = calibration_cases(REPO / "tests/fixtures", tmp_path / "cases", p3_observe(make_checker))
    assert sorted(c["name"] for c in cases) == sorted(CALIBRATION_FIXTURES)
    for case in cases:
        assert case["findings"], case["name"]
        assert any(not passed for passed in case["checks"].values()), case["name"]


@pytest.mark.browser
def test_calibrate__real_browser_inside_the_attempt__reports_each_fixtures_expected_finding(ollama, tmp_path):
    """Catches: the browser checker refusing or mis-scoring fixtures inside a real attempt record."""
    config = os.environ.get("PLAYGROUND_BROWSER_CONFIG")
    if not config:
        pytest.skip("requires approved local browser host: set PLAYGROUND_BROWSER_CONFIG")
    from dataclasses import replace

    from playground.reviewer_live import browser_factory

    state, endpoint = ollama
    state.block_first = True
    env = replace(environment(), browser=browser_factory(json.loads(Path(config).read_text())))

    assert run(tmp_path, endpoint, "reviewer-calibrate", "--canary", env=env) == 0

    _, summary = written(tmp_path, "reviewer-calibration")
    stored = Records(tmp_path / "records", REPO).read(summary["attempt_id"])
    seen = next(e["data"] for e in stored["log"] if e["kind"] == "calibration_observation")
    for item in seen:
        expected = json.loads((REPO / "tests/fixtures/broken" / item["name"] / "case.json").read_text())
        assert expected["finding"] in item["findings"], item["name"]
