"""Fake HTTP and supervisor coverage for the isolated Ollama reviewer route."""

from __future__ import annotations

import json
import multiprocessing
import select
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from playground.contracts import Limits, Priority, Reading, Review, Spec
from playground.fakes import FakeChecker, FakeGateway, FakeTools
from playground.gates import EASTERN, Guard, Stop
from playground.pascal.activity import Activity, Monitor, PriorityHost
from playground.records import Records
from playground.review import CALIBRATION_FIXTURES, Calibration
from playground.reviewer_ollama import OllamaReviewer
from playground.runner import Services, _reviewer_supervisor_refusal, run_attempt

REPO = Path(__file__).resolve().parents[1]
MODEL = "qwen3.8:27b-dflash2-nvfp4-64k"
DIGEST = "d" * 64
BUILDER_MODELS = (("fake-builder", "fake-builder-digest"),)


class ServerState:
    def __init__(self):
        self.models = [{"name": MODEL, "digest": DIGEST}]
        self.responses = []
        self.payloads = []
        self.request_ids = []
        self.block = False
        self.release = threading.Event()
        self.chat_started = threading.Event()
        self.disconnected = threading.Event()
        self.lock = threading.Lock()
        self.delay = 0
        self.drop = False
        self.change_digest_after_chat = False


@pytest.fixture
def ollama_server():
    state = ServerState()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _send(self, status, payload, declared_length=None):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data) if declared_length is None else declared_length))
            self.end_headers()
            try:
                self.wfile.write(data)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if self.path != "/api/tags":
                self._send(404, {"error": "unknown"})
                return
            with state.lock:
                models = list(state.models)
            self._send(200, {"models": models})

        def do_POST(self):
            if self.path != "/api/chat":
                self._send(404, {"error": "unknown"})
                return
            data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            with state.lock:
                state.payloads.append(json.loads(data))
                state.request_ids.append(self.headers.get("X-Playground-Request-ID"))
                response = (
                    state.responses.pop(0)
                    if state.responses
                    else {
                        "status": 200,
                        "body": {
                            "model": MODEL,
                            "message": {
                                "role": "assistant",
                                "content": "DIAGNOSIS: A page defect.\nNEXT STEP: Check it.",
                            },
                            "done": True,
                            "eval_count": 24,
                        },
                    }
                )
                should_block, delay, should_drop = state.block, state.delay, state.drop
                state.chat_started.set()
            if should_block:
                until = time.monotonic() + 10
                while not state.release.is_set() and time.monotonic() < until:
                    readable, _, _ = select.select([self.connection], [], [], 0.025)
                    if readable:
                        try:
                            closed = not self.connection.recv(1, socket.MSG_PEEK)
                        except OSError:
                            closed = True
                        if closed:
                            state.disconnected.set()
                            return
            if delay:
                time.sleep(delay)
            if should_drop:
                self.close_connection = True
                return
            if response.get("raw") is not None:
                self._send(
                    response.get("status", 200),
                    response["raw"],
                    response.get("declared_length"),
                )
                if response.get("declared_length") is not None:
                    self.close_connection = True
            else:
                self._send(response.get("status", 200), response["body"])
            if state.change_digest_after_chat:
                with state.lock:
                    state.models = [{"name": MODEL, "digest": "e" * 64}]

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}"
    finally:
        state.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def client(endpoint, *, timeout=2):
    return OllamaReviewer(endpoint, MODEL, DIGEST, timeout=timeout)


def request(reviewer, request_id, prompt="fixture note", cap=40):
    reviewer.begin(request_id, prompt, cap, time.monotonic() + 3)
    return reviewer.poll(request_id)


def test_ollama_reviewer__payload_is_one_fresh_nonstreaming_message(ollama_server):
    state, endpoint = ollama_server
    reviewer = client(endpoint)

    assert request(reviewer, "fixture-1", "first page").text.startswith("DIAGNOSIS:")
    assert request(reviewer, "fixture-2", "second page").text.startswith("DIAGNOSIS:")
    assert reviewer.identity() == (reviewer.profile_hash, ((MODEL, DIGEST),))
    assert [payload["messages"] for payload in state.payloads] == [
        [{"role": "user", "content": "first page"}],
        [{"role": "user", "content": "second page"}],
    ]
    assert all(payload["stream"] is False for payload in state.payloads)
    assert all(payload["keep_alive"] == 0 for payload in state.payloads)
    assert all(payload["options"] == {"num_predict": 40} for payload in state.payloads)
    assert all(payload["model"] == MODEL and "tools" not in payload for payload in state.payloads)
    assert state.request_ids == ["fixture-1", "fixture-2"]


@pytest.mark.parametrize(
    "response,problem",
    [
        ({"status": 500, "body": {"error": "server error"}}, "reviewer_http_error"),
        ({"status": 200, "body": {"error": "model error"}}, "reviewer_model_error"),
        (
            {"status": 200, "body": {"model": "wrong", "done": True, "eval_count": 2}},
            "reviewer_model_mismatch",
        ),
        ({"status": 200, "body": {"model": MODEL, "done": False, "eval_count": 2}}, "reviewer_incomplete"),
        (
            {
                "status": 200,
                "body": {"model": MODEL, "done": True, "done_reason": "length", "eval_count": 40},
            },
            "reviewer_incomplete",
        ),
        ({"status": 200, "body": {"model": MODEL, "done": True}}, "reviewer_invalid_usage"),
        ({"status": 200, "body": {"model": MODEL, "done": True, "eval_count": -1}}, "reviewer_invalid_usage"),
        ({"status": 200, "body": {"model": MODEL, "done": True, "eval_count": 41}}, "reviewer_invalid_usage"),
        (
            {
                "status": 200,
                "body": {"model": MODEL, "message": {"content": " "}, "done": True, "eval_count": 2},
            },
            "reviewer_empty_content",
        ),
        ({"status": 200, "raw": b"{"}, "reviewer_invalid_response"),
        (
            {"status": 200, "raw": b'{"a":' * 10000 + b"0" + b"}" * 10000},
            ("reviewer_invalid_response", "reviewer_model_mismatch"),
        ),
        ({"status": 200, "raw": b'{"n":' + b"9" * 5000 + b"}"}, "reviewer_invalid_response"),
    ],
)
def test_ollama_reviewer__invalid_complete_response_is_a_soft_miss(ollama_server, response, problem):
    state, endpoint = ollama_server
    state.responses.append(response)

    result = request(client(endpoint), "fixture-1")

    expected = problem if isinstance(problem, tuple) else (problem,)
    assert result.problem in expected
    assert result.transport_complete is True


def test_ollama_reviewer__disconnect_timeout_is_a_soft_miss(ollama_server):
    state, endpoint = ollama_server
    state.delay = 0.3

    result = request(client(endpoint, timeout=0.05), "fixture-1")

    assert result.problem == "request_timeout"
    assert result.transport_complete is False


def test_ollama_reviewer__dropped_connection_is_a_soft_miss(ollama_server):
    state, endpoint = ollama_server
    state.drop = True

    result = request(client(endpoint), "fixture-1")

    assert result.problem == "reviewer_connection_lost"
    assert result.transport_complete is False


def test_ollama_reviewer__truncated_content_length_is_a_soft_miss(ollama_server):
    state, endpoint = ollama_server
    state.responses.append({"raw": b'{"model":"' + MODEL.encode() + b'"}', "declared_length": 100})

    result = request(client(endpoint), "fixture-1")

    assert result.problem == "reviewer_connection_lost"
    assert result.transport_complete is False


def test_reviewer_supervisor__swap_growth_checks_parent_and_worker_observations():
    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    spec = attempt_spec(now, client("http://127.0.0.1:12345"))
    history = [(30.0, 0.2, "external")]
    worker_reading = {
        "at": 31.0,
        "free_gib": 20,
        "swap_gib": 0.71,
        "pressure": "normal",
        "mains": True,
        "own_gib": 8,
        "tool_gib": 1,
        "awake_seconds": 7200,
        "cause": "external",
    }

    with pytest.raises(Stop, match="swap_growth") as raised:
        Guard.validate_reading(
            spec,
            worker_reading,
            31.0,
            swaps=history,
            emit=lambda *_: None,
        )
    assert raised.value.outcome == "operational_abort"


@pytest.mark.parametrize(
    "reading,admission,reason,outcome",
    [
        (Reading(31, 20, swap_gib=0.5, own_gib=11, cause="external"), False, "own_memory_limit", "failed"),
        (Reading(31, 20, swap_gib=0.5, tool_gib=99, cause="external"), False, "tool_memory_limit", "failed"),
        (Reading(31, 20, swap_gib=0.5, cause="external"), True, "swap_growth", "setup_failure"),
    ],
)
def test_guard__memory_limit_and_admission_precede_swap_outcome(reading, admission, reason, outcome):
    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    spec = attempt_spec(now, client("http://127.0.0.1:12345"))
    history = [(30.0, 0.0, "self")]

    with pytest.raises(Stop) as raised:
        Guard.validate_reading(
            spec,
            reading,
            31.0,
            admission=admission,
            swaps=history,
            emit=lambda *_: None,
        )

    assert raised.value.reason == reason
    assert raised.value.outcome == outcome


@pytest.mark.parametrize(
    "priority,expected",
    [
        (Priority(time.monotonic(), protected_in_seconds=float("nan")), "priority_unknown"),
        (
            Priority(
                time.monotonic(),
                captain_active=True,
                captain_at=time.monotonic() + 60,
                protected_in_seconds=float("nan"),
            ),
            "captain_activity",
        ),
    ],
)
def test_reviewer_supervisor__invalid_priority_cannot_extend_inference(priority, expected):
    from dataclasses import replace
    from types import SimpleNamespace

    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    clock = SharedClock(now)
    priority = replace(priority, at=time.monotonic())

    class Host:
        def priority(self):
            return priority

        def memory(self):
            raise AssertionError("memory is not sampled before priority passes")

    reviewer = client("http://127.0.0.1:12345")
    spec = attempt_spec(now, reviewer)
    activity = Activity()
    activity.idle_sample(100)
    result = _reviewer_supervisor_refusal(
        SimpleNamespace(clock=clock, host=Host()),
        spec,
        activity,
        time.monotonic(),
        [],
        False,
        lambda _reading: None,
        lambda: None,
    )

    assert result[1] == expected
    if expected == "captain_activity":
        assert result[3] is False


def test_reviewer_supervisor__invalid_memory_is_recorded_as_error_before_serialization():
    from types import SimpleNamespace

    from playground.records import encode

    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    clock = SharedClock(now)
    activity = Activity()
    activity.idle_sample(100)
    errors = []
    memories = []

    class Host:
        def priority(self):
            return Priority(time.monotonic())

        def memory(self):
            return Reading(time.monotonic(), 20, awake_seconds=float("nan"))

    result = _reviewer_supervisor_refusal(
        SimpleNamespace(clock=clock, host=Host()),
        attempt_spec(now, client("http://127.0.0.1:12345")),
        activity,
        time.monotonic() - 3,
        [],
        False,
        lambda kind, reading: memories.append((kind, reading)),
        lambda: errors.append({"type": "InvalidReading"}),
    )

    assert result[1] == "invalid_reading"
    assert memories == []
    assert errors == [{"type": "InvalidReading"}]
    assert encode(errors[0]) == '{"type": "InvalidReading"}'


def test_guard__window_uses_utc_order_during_repeated_daylight_hour():
    now = datetime(2026, 11, 1, 1, 45, tzinfo=EASTERN, fold=0)
    spec = attempt_spec(now, client("http://127.0.0.1:12345"))
    spec = Spec(
        **{
            **spec.__dict__,
            "window_start": datetime(2026, 11, 1, 1, 0, tzinfo=EASTERN, fold=0),
            "window_end": datetime(2026, 11, 1, 1, 45, tzinfo=EASTERN, fold=1),
        }
    )

    assert Guard.window_open(spec, now)


def test_ollama_reviewer__model_identity_requires_one_exact_inventory_match(ollama_server):
    state, endpoint = ollama_server
    reviewer = client(endpoint)
    state.models = []
    with pytest.raises(ValueError, match="absent or ambiguous"):
        reviewer.identity()
    state.models = [{"name": MODEL, "digest": DIGEST}, {"name": MODEL, "digest": DIGEST}]
    with pytest.raises(ValueError, match="absent or ambiguous"):
        reviewer.identity()
    state.models = [{"name": MODEL, "digest": "e" * 64}]
    with pytest.raises(ValueError, match="digest changed"):
        reviewer.identity()


def test_ollama_reviewer__explicit_latest_is_not_invented(ollama_server):
    state, endpoint = ollama_server
    with pytest.raises(ValueError, match="approved"):
        OllamaReviewer(endpoint, "qwen3.6-35b-a3b", DIGEST)
    state.models = [{"name": "qwen3.6-35b-a3b:latest", "digest": DIGEST}]
    latest = OllamaReviewer(endpoint, "qwen3.6-35b-a3b:latest", DIGEST)
    assert latest.identity()[1] == (("qwen3.6-35b-a3b:latest", DIGEST),)


def test_ollama_reviewer__inventory_drift_after_request_fails_closed(ollama_server):
    state, endpoint = ollama_server
    state.change_digest_after_chat = True

    with pytest.raises(Exception, match="configuration_drift"):
        request(client(endpoint), "fixture-1")


class SharedClock:
    def __init__(self, now):
        self.epoch = multiprocessing.get_context("fork").Value("d", now.timestamp())

    def now(self):
        return datetime.fromtimestamp(self.epoch.value, timezone.utc).astimezone(EASTERN)

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)


class AdmittedHost:
    def __init__(self):
        self.protected = multiprocessing.get_context("fork").Value("b", False)

    def priority(self):
        return Priority(time.monotonic(), protected_active=bool(self.protected.value))

    def memory(self):
        from playground.contracts import Reading

        return Reading(time.monotonic(), 20, own_gib=8, tool_gib=1)

    def admits_live(self, spec):
        return bool(spec.review and spec.review.arm == "calibration")


def attempt_spec(now, reviewer):
    review = Review(
        "calibration",
        builder_requests=0,
        reviewer_requests=6,
        reviewer_profile_hash=reviewer.profile_hash,
        reviewer_models=((MODEL, DIGEST),),
    )
    spec = Spec(
        "ollama-calibration",
        "night",
        0,
        "calibration fixture",
        "six deliberately broken pages",
        "fake-builder-profile",
        "fake-builder-profile-hash",
        BUILDER_MODELS,
        now,
        now + timedelta(hours=3),
        limits=Limits(
            requests=6, tool_calls=1, reply_tokens=400, request_seconds=2, tool_seconds=2, elapsed_seconds=12
        ),
        admission_reference="nightshift-reviewer-calibration:fake",
        review=review,
    )
    return spec


def fixture_cases():
    return [
        {
            "name": name,
            "files": {"index.html": f"<p>{name}</p>"},
            "checks": {"fixture": False},
            "findings": [],
            "screenshots": [{"path": "/private/shot.png", "sha256": "fixture", "seed": 42}],
        }
        for name in CALIBRATION_FIXTURES
    ]


def live_attempt(state, endpoint, tmp_path):
    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    clock = SharedClock(now)
    reviewer = client(endpoint)
    spec = attempt_spec(now, reviewer)
    host = AdmittedHost()
    activity = Activity()
    monitor = Monitor(activity, read_idle=lambda: 100)
    tools = FakeTools(clock)
    services = Services(
        clock,
        PriorityHost(host, activity),
        FakeGateway(clock, spec.profile_hash, spec.models),
        tools,
        FakeChecker(),
        activity_monitor=monitor,
        reviewer=reviewer,
    )
    records = Records(tmp_path / "private-records", REPO)
    return spec, host, activity, services, records, reviewer


@pytest.mark.parametrize("signal", ["captain", "protected", "dawn"])
def test_reviewer_supervisor__blocking_request_is_owned_and_safety_stays_live(
    ollama_server, tmp_path, signal
):
    state, endpoint = ollama_server
    state.block = True
    spec, host, activity, services, records, _ = live_attempt(state, endpoint, tmp_path)
    result = []
    thread = threading.Thread(
        target=lambda: result.append(run_attempt(spec, Calibration(fixture_cases()), services, records)),
        daemon=True,
    )
    thread.start()
    assert state.chat_started.wait(3)
    signal_at = time.monotonic()
    if signal == "captain":
        activity.human_signal()
        expected = "captain_activity"
    elif signal == "protected":
        host.protected.value = True
        expected = "protected_job"
    else:
        services.clock.epoch.value = datetime(2026, 11, 9, 6, 0, tzinfo=EASTERN).timestamp()
        expected = "night_window"
    thread.join(3)
    state.release.set()

    assert not thread.is_alive()
    assert state.disconnected.wait(1)
    assert time.monotonic() - signal_at <= 2
    record = result[0]
    assert record["outcome"]["kind"] == "upstream_release_unproven"
    cancellation = next(item["data"] for item in record["log"] if item["kind"] == "cancellation")
    assert cancellation["reason"] == expected
    assert cancellation["request_ack"] is True
    assert cancellation["seconds"] <= 2
    assert cancellation["server_release_proven"] is False
    cleanup = next(item["data"] for item in record["log"] if item["kind"] == "transport_cleanup")
    assert cleanup["local_complete"] is True
    assert cleanup["upstream_released"] is False


def test_reviewer_supervisor__invalid_replies_continue_all_six_fixtures(ollama_server, tmp_path):
    state, endpoint = ollama_server
    state.responses = [
        {"status": 200, "body": {"error": "model error"}},
        {"status": 200, "body": {"model": MODEL, "done": False, "eval_count": 5}},
        {"status": 200, "body": {"model": "other", "done": True, "eval_count": 5}},
        {"status": 200, "body": {"model": MODEL, "done": True, "eval_count": 999}},
        {"status": 200, "raw": b"{"},
        {"status": 500, "body": {"error": "HTTP failure"}},
    ]
    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    clock = SharedClock(now)
    reviewer = client(endpoint)
    spec = attempt_spec(now, reviewer)
    host = AdmittedHost()
    activity = Activity()
    monitor = Monitor(activity, read_idle=lambda: 100)
    tools = FakeTools(clock)
    services = Services(
        clock,
        PriorityHost(host, activity),
        FakeGateway(clock, spec.profile_hash, spec.models),
        tools,
        FakeChecker(),
        activity_monitor=monitor,
        reviewer=reviewer,
    )
    records = Records(tmp_path / "private-records", REPO)

    record = run_attempt(spec, Calibration(fixture_cases()), services, records)

    calibration = record["review"]["calibration"]
    assert len(state.payloads) == 6, (
        record["outcome"],
        [
            (entry["kind"], entry["data"].get("reason") if isinstance(entry["data"], dict) else entry["data"])
            for entry in record["log"]
        ],
    )
    assert [case["status"] for case in calibration["cases"]] == [
        "reviewer_model_error",
        "reviewer_incomplete",
        "reviewer_model_mismatch",
        "reviewer_invalid_usage",
        "reviewer_invalid_response",
        "reviewer_http_error",
    ]
    assert all(payload["messages"] and len(payload["messages"]) == 1 for payload in state.payloads)


def test_reviewer_supervisor__socket_timeout_is_miss_and_next_fixture_runs(ollama_server, tmp_path):
    state, endpoint = ollama_server
    state.delay = 0.3
    now = datetime(2026, 11, 9, 3, 0, tzinfo=EASTERN)
    clock = SharedClock(now)
    reviewer = client(endpoint, timeout=0.05)
    spec = attempt_spec(now, reviewer)
    host = AdmittedHost()
    activity = Activity()
    monitor = Monitor(activity, read_idle=lambda: 100)
    tools = FakeTools(clock)
    services = Services(
        clock,
        PriorityHost(host, activity),
        FakeGateway(clock, spec.profile_hash, spec.models),
        tools,
        FakeChecker(),
        activity_monitor=monitor,
        reviewer=reviewer,
    )
    records = Records(tmp_path / "private-records", REPO)

    record = run_attempt(spec, Calibration(fixture_cases()), services, records)

    assert len(state.payloads) == 6
    assert all(case["status"] == "request_timeout" for case in record["review"]["calibration"]["cases"])
    assert record["outcome"]["kind"] == "upstream_release_unproven"
