"""Public runner checks with the frozen Pascal client and an owned mock peer.

The peer models upstream work separately from local socket completion. No live
model, Hermes state, or desktop input is used.
"""

import json
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import pytest

from playground.contracts import Approval, Limits, Request, Spec, Tool
from playground.fakes import FakeChecker, FakeGateway, FakeHost, FakeTools
from playground.gates import Stop
from playground.pascal.activity import Activity, MacIdle
from playground.pascal.integration import StagedIntegration
from playground.pascal.profile import Profile
from playground.records import Records
from playground.runner import Services, run_attempt
from playground.sandbox import FileTools


REPO = Path(__file__).resolve().parents[1]


class RealtimeClock:
    def __init__(self):
        self.origin = time.monotonic()

    def monotonic(self):
        return time.monotonic()

    def now(self):
        return datetime(2026, 11, 5, 15, tzinfo=timezone.utc) + timedelta(
            seconds=time.monotonic() - self.origin
        )

    def sleep(self, seconds):
        time.sleep(seconds)


class Peer:
    def __init__(self, store, clock):
        self.store = store
        self.clock = clock
        self.calls = []
        self.cancellations = []
        self.ordering = []
        self.started = threading.Event()
        self.released = threading.Event()
        self.local_disconnected = threading.Event()
        self.identity = None
        self.mode = "reply"
        self.ack = "owned"
        self.worker_pid = None
        self.release_at = None
        self.release_record_at = None
        self.release_delay = 0
        self.human = {"id": "human:1", "cancelled": False}
        peer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def body(self):
                return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))

            def reply(self, value):
                content = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                try:
                    self.wfile.write(content)
                except (BrokenPipeError, ConnectionResetError):
                    peer.local_disconnected.set()

            def do_GET(self):
                # Reading the real store here makes start ordering observable
                # at the first actual HTTP call, rather than supplying a receipt.
                record = peer.store.read("pascal-attempt")
                peer.ordering.append((record["time"]["start"], record["outcome"]))
                self.reply(peer.identity)

            def do_POST(self):
                request = self.body()
                peer.calls.append(request)
                peer.started.set()
                if peer.mode in ("crash", "kill"):
                    os.kill(peer.worker_pid(), signal.SIGKILL if peer.mode == "kill" else signal.SIGTERM)
                if peer.mode != "reply":
                    peer.released.wait(4)
                self.reply(
                    {
                        "owner": request["owner"],
                        "request_id": request["request_id"],
                        "identity": peer.identity,
                        "text": "mock model answer",
                        "tokens": 4,
                        "cut_off": False,
                    }
                )

            def do_DELETE(self):
                owner = self.body()["owner"]
                request_id = unquote(self.path.removeprefix("/playground/v1/requests/"))
                peer.cancellations.append((owner, request_id))
                matching = any(c["owner"] == owner and c["request_id"] == request_id for c in peer.calls)
                released = matching and peer.ack == "owned"
                if released:
                    time.sleep(peer.release_delay)
                    peer.release_at = peer.release_at or time.monotonic()
                    peer.release_record_at = peer.clock.now()
                    peer.released.set()
                self.reply(
                    {
                        "owner": owner if peer.ack != "foreign" else "human-owner",
                        "request_id": request_id,
                        "upstream_released": released if peer.ack == "owned" else peer.ack != "missing",
                    }
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.released.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)


def events(record, kind):
    return [e["data"] for e in record["log"] if e["kind"] == kind]


def hold_activity_update(activity, entered):
    activity._close = lambda _: (entered.set(), time.sleep(10))
    activity.idle_sample(0)


@pytest.fixture
def staged(tmp_path):
    store = Records(tmp_path / "records", REPO)
    clock = RealtimeClock()
    source = Profile(REPO / "tests/fixtures/pascal-profile")
    peer = Peer(store, clock)
    peer.identity = {
        "protocol": "playground-p2-mock-v1",
        "profile_hash": source.hash,
        "model": source.config["model"]["default"],
        "model_digest": "mock:fixture",
    }
    integration = StagedIntegration(
        source.root, tmp_path / "staged-profile", FakeHost(clock), peer.endpoint, peer.identity
    )
    integration.monitor.read_idle = lambda: 30
    services = Services.staged_pascal(clock, integration, FakeTools(clock), FakeChecker())
    spec = Spec(
        "pascal-attempt",
        "day",
        0,
        "synthetic",
        "mock-only brief",
        "pascal-staged",
        source.hash,
        integration.gateway.models,
        clock.now(),
        clock.now() + timedelta(hours=1),
        Limits(elapsed_seconds=8, request_seconds=5, tool_seconds=3),
    )
    spec = replace(spec, approval=Approval("synthetic-approval", clock.now(), "captain", spec.binding()))
    # Worker identity comes from its durable event, never a guessed global PID.
    peer.worker_pid = lambda: events(store.read(spec.attempt_id), "worker")[0]["pid"]
    yield spec, services, store, integration, peer
    peer.close()
    # run_attempt owns monitor lifetime. No gateway request is ever made by
    # test teardown, which could otherwise hide missing supervisor cleanup.


def test_pascal__mock_reply__start_precedes_transport_and_policy_is_truthful(staged):
    spec, services, store, integration, peer = staged
    peer.release_delay = 0.05  # A terminal timestamp must include delayed parent cleanup.
    record = run_attempt(spec, (Request("first"), Request("fresh second")), services, store)
    assert record["outcome"]["status"] == "passed"
    assert len(peer.calls) == 2
    assert all(start and outcome is None for start, outcome in peer.ordering)
    assert record["local_only_proof"]["mode"] == "staged-pascal-mock-only"
    assert "127.0.0.1:" in record["local_only_proof"]["network_log"][0]["inference"]
    assert events(record, "transport_cleanup")[-1]["upstream_released"] is True
    assert events(record, "transport_cleanup")[-1]["local_complete"] is True
    assert datetime.fromisoformat(record["time"]["end"]["utc"]) >= peer.release_record_at
    assert all(len(c["request"]["messages"]) == 2 for c in peer.calls)
    assert integration.monitor.thread.is_alive() is False


@pytest.mark.parametrize("source", ["message", "mac"])
def test_pascal__human_signal__owned_release_and_local_completion_within_two_seconds(staged, source):
    spec, services, store, integration, peer = staged
    peer.mode = "stall"
    observed = {}
    input_at = {"at": None}
    if source == "mac":
        integration.monitor.read_idle = lambda: (
            30 if input_at["at"] is None else time.monotonic() - input_at["at"]
        )

    def signal_activity():
        assert peer.started.wait(2)
        observed["at"] = time.monotonic()
        if source == "message":
            observed["result"] = integration.before_human_turn(lambda turn: turn, peer.human)
            observed["dispatched_at"] = time.monotonic()
        else:
            input_at["at"] = observed["at"]

    sender = threading.Thread(target=signal_activity)
    sender.start()
    record = run_attempt(spec, (Request("blocked mock"), Request("must never start")), services, store)
    sender.join(2)
    cleanup = events(record, "transport_cleanup")[-1]
    assert record["outcome"]["kind"] == "captain_activity"
    assert cleanup["target_met"] is True
    assert cleanup["local_complete"] and cleanup["upstream_released"]
    assert peer.release_at - observed["at"] <= 2
    assert time.monotonic() - observed["at"] <= 2
    assert len(peer.calls) == 1
    assert set(peer.cancellations) == {(integration.gateway.owner, "pascal-attempt:1")}
    assert peer.human == {"id": "human:1", "cancelled": False}
    if source == "message":
        assert observed["result"] is peer.human
        assert observed["dispatched_at"] - observed["at"] < 0.1


@pytest.mark.parametrize("ack", ["missing", "foreign"])
def test_pascal__unowned_or_missing_ack__local_exit_cannot_certify_release_or_allow_retry(staged, ack):
    spec, services, store, integration, peer = staged
    peer.mode, peer.ack = "stall", ack
    sender = threading.Thread(target=lambda: peer.started.wait(2) and integration.activity.human_signal())
    sender.start()
    record = run_attempt(spec, (Request("blocked mock"), Request("never")), services, store)
    sender.join(2)
    cleanup = events(record, "transport_cleanup")[-1]
    assert cleanup["local_complete"] is True
    assert cleanup["upstream_released"] is False
    assert cleanup["target_met"] is False
    assert record["outcome"]["kind"] == "upstream_release_unproven"
    assert record["time"]["end"] and record["written_grade"]
    assert len(peer.calls) == 1
    # A new fake attempt also cannot bypass unresolved staged cleanup.
    retry = replace(spec, attempt_id="retry")
    retry_services = Services(
        services.clock,
        FakeHost(services.clock),
        FakeGateway(services.clock, spec.profile_hash, spec.models),
        FakeTools(services.clock),
        FakeChecker(),
    )
    refused = run_attempt(retry, (Request("must remain fenced"),), retry_services, store)
    assert refused["outcome"]["kind"] == "upstream_release_unproven"
    assert events(refused, "request") == []


def test_pascal__timeout_without_ack__shares_one_cleanup_budget(staged):
    spec, services, store, integration, peer = staged
    peer.mode, peer.ack = "stall", "missing"
    limits = replace(spec.limits, request_seconds=1, elapsed_seconds=5)
    spec = replace(spec, limits=limits)
    spec = replace(spec, approval=replace(spec.approval, binding=spec.binding()))
    started = time.monotonic()
    record = run_attempt(spec, (Request("bounded timeout"),), services, store)
    assert record["outcome"]["kind"] == "upstream_release_unproven"
    assert time.monotonic() - started <= 5
    assert record["resources"]["elapsed_seconds"] <= 5
    assert events(record, "transport_cleanup")[-1]["upstream_released"] is False


@pytest.mark.parametrize("mode", ["crash", "kill"])
def test_pascal__worker_dies_with_request__supervisor_releases_and_finalizes(staged, mode):
    spec, services, store, integration, peer = staged
    peer.mode = mode
    record = run_attempt(spec, (Request("die after upstream dispatch"),), services, store)
    assert record["outcome"]["kind"] == "worker_crash"
    assert events(record, "transport_cleanup")[-1]["local_complete"] is True
    assert events(record, "transport_cleanup")[-1]["upstream_released"] is True
    assert peer.released.is_set()
    assert record["time"]["end"] and record["written_grade"]
    assert store.recover(services.clock.now()) == []


def test_pascal__activity_reader_survives_dead_writer():
    activity = Activity()
    ctx = multiprocessing.get_context("fork")
    entered = ctx.Event()
    writer = ctx.Process(target=hold_activity_update, args=(activity, entered))
    writer.start()
    try:
        assert entered.wait(2)
        writer.kill()
        writer.join(2)
        assert not writer.is_alive()
        started = time.monotonic()
        state = activity.state()
        assert time.monotonic() - started < 0.1
        assert state[0] is True
    finally:
        if writer.is_alive():
            writer.kill()
            writer.join(2)


def test_pascal__supervisor_lost__recovery_finalizes_without_inventing_release(staged):
    spec, services, store, integration, peer = staged
    ctx = multiprocessing.get_context("fork")

    peer.mode = "stall"

    def abandon():
        run_attempt(spec, (Request("orphaned mock request"),), services, store)

    owner = ctx.Process(target=abandon)
    owner.start()
    try:
        assert peer.started.wait(2)
        started = time.monotonic()
        owner.kill()
        owner.join(2)
        assert owner.exitcode == -signal.SIGKILL
        assert peer.released.wait(0.1) is False
        assert time.monotonic() - started <= 2
    finally:
        if owner.is_alive():
            owner.kill()
            owner.join(2)
    retry = replace(spec, attempt_id="pre-recovery-retry")
    with pytest.raises(Stop, match="upstream_release_unproven"):
        store.reserve_request(retry, services.clock.now(), "must remain fenced")
    retry_services = Services(
        services.clock,
        FakeHost(services.clock),
        FakeGateway(services.clock, spec.profile_hash, spec.models),
        FakeTools(services.clock),
        FakeChecker(),
    )
    refused = run_attempt(retry, (Request("must remain fenced"),), retry_services, store)
    assert refused["outcome"]["kind"] == "upstream_release_unproven"
    assert events(refused, "request") == []
    recovered = store.recover(services.clock.now())
    assert len(recovered) == 1
    assert recovered[0]["outcome"]["kind"] == "upstream_release_unproven"
    assert recovered[0]["time"]["end"] and recovered[0]["written_grade"]
    assert store.recover(services.clock.now()) == []


def test_pascal__request_intent_commit__fences_dispatch_race(staged):
    spec, services, store, integration, peer = staged
    earlier = replace(spec, attempt_id="earlier")
    later = replace(spec, attempt_id="later")
    store.start(earlier, services.clock.now())
    store.start(later, services.clock.now())
    store.event(earlier.attempt_id, "network_policy", {"mode": "staged-pascal-mock-only"})
    store.event(later.attempt_id, "network_policy", {"mode": "staged-pascal-mock-only"})
    store.reserve_request(later, services.clock.now(), "later request")
    store.event(earlier.attempt_id, "request", {"id": "earlier:1"})
    with pytest.raises(Stop, match="upstream_release_unproven"):
        store.event(later.attempt_id, "request", {"id": "later:1"})


def test_pascal__recovery__honors_durable_cleanup_receipt(staged):
    spec, services, store, integration, peer = staged
    store.start(spec, services.clock.now())
    store.event(spec.attempt_id, "network_policy", {"mode": "staged-pascal-mock-only"})
    store.event(spec.attempt_id, "request", {"id": "pascal-attempt:1"})
    store.event(
        spec.attempt_id,
        "transport_cleanup",
        {"local_complete": True, "upstream_released": True},
    )
    recovered = store.recover(services.clock.now())
    assert len(recovered) == 1
    assert recovered[0]["outcome"]["kind"] == "incomplete_run"
    retry = replace(spec, attempt_id="after-recovery")
    store.reserve(retry, services.clock.now())
    store.reserve_request(retry, services.clock.now(), "fresh")


def test_pascal__supervisor_lost__kills_blocked_tool_before_ack(staged, tmp_path):
    spec, services, store, integration, peer = staged
    services.tools = FileTools(tmp_path / "orphaned-tools")
    os.mkfifo(services.tools.workspace / "blocked")
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    ctx = multiprocessing.get_context("fork")
    recorded = ctx.Event()
    hold_supervisor = ctx.Event()

    def abandon():
        original_event = store.event

        def pause_after_record(attempt_id, kind, data, now=None, elapsed=None):
            original_event(attempt_id, kind, data, now, elapsed)
            if kind == "tool_started":
                recorded.set()
                hold_supervisor.wait(10)

        store.event = pause_after_record
        run_attempt(spec, (Tool("read", "blocked"),), services, store)

    owner = ctx.Process(target=abandon)
    owner.start()
    try:
        assert recorded.wait(5)
        pid = events(store.read(spec.attempt_id), "tool_started")[-1]["owned_pid"]
        owner.kill()
        owner.join(2)
        assert owner.exitcode == -signal.SIGKILL
        until = time.monotonic() + 2
        while time.monotonic() < until:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            pytest.fail("owned confined tool survived supervisor loss")
        assert unrelated.poll() is None
    finally:
        if owner.is_alive():
            owner.kill()
            owner.join(2)
        unrelated.kill()
        unrelated.wait(timeout=2)


def test_pascal__blocked_confined_tool__activity_kills_only_owned_work(staged, tmp_path):
    spec, services, store, integration, peer = staged
    services.tools = FileTools(tmp_path / "tools")
    os.mkfifo(services.tools.workspace / "blocked")
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    observed = {}

    def signal_activity():
        until = time.monotonic() + 2
        while time.monotonic() < until:
            try:
                handles = events(store.read(spec.attempt_id), "tool_started")
            except KeyError:
                handles = []
            if handles:
                observed["pid"] = handles[-1]["owned_pid"]
                observed["at"] = time.monotonic()
                integration.activity.human_signal()
                return
            time.sleep(0.01)

    sender = threading.Thread(target=signal_activity)
    sender.start()
    try:
        record = run_attempt(spec, (Request("before tool"), Tool("read", "blocked")), services, store)
        sender.join(2)
        assert record["outcome"]["kind"] == "captain_activity"
        assert events(record, "transport_cleanup")[-1]["target_met"] is True
        assert time.monotonic() - observed["at"] <= 2
        until = time.monotonic() + 1
        while time.monotonic() < until:
            try:
                os.kill(observed["pid"], 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        else:
            pytest.fail("owned confined tool survived cancellation")
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait(timeout=2)


@pytest.mark.parametrize("idle", [float("nan"), -1])
def test_pascal__unknown_activity__denies_before_service_dispatch(staged, idle):
    spec, services, store, integration, peer = staged
    integration.monitor.read_idle = lambda: idle
    record = run_attempt(spec, (Request("must never start"),), services, store)
    assert record["outcome"]["kind"] == "priority_unknown"
    assert peer.ordering == []
    assert peer.calls == []


def test_pascal__real_python_macos_read__returns_input_age_under_two_seconds():
    started = time.monotonic()
    idle = MacIdle()()
    assert 0 <= idle < float("inf")
    assert time.monotonic() - started < 2
