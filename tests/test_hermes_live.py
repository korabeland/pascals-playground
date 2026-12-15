"""Hermes API and Nightshift submission behavior with local fakes only."""

import json
import os
import threading
import time
import tomllib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from playground.pascal.activity import Activity, Monitor, PriorityHost
from playground.pascal.builders import select_builder_profile
from playground.pascal.gateway import HermesGateway, HermesRunFailed
from playground.pascal.profile import Profile
from playground.contracts import Spec
from playground.review import BuilderOnlyLoop
from playground.transport import HermesControl, policy


REPO = Path(__file__).resolve().parents[1]
PROFILE = REPO / "tests/fixtures/pascal-profile"
CAPABILITIES = {
    "platform": "hermes-agent",
    "features": {"run_submission": True, "run_status": True, "run_stop": True},
}


class HermesFake:
    def __init__(self, *, toolsets=None, status="completed"):
        self.toolsets = toolsets if toolsets is not None else [{"enabled": False, "tools": []}]
        self.status = status
        self.served_model = "qwen3.6-35b-a3b"
        self.output_tokens = 4
        self.error = None  # Hermes's own error text on a failed run
        self.slow_status_reads = 0  # the next N run-status reads answer after the client's 250 ms timeout
        self.status_reads = 0
        self.body = None
        self.started = threading.Event()
        self.server = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, value, code=200):
                data = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                assert self.headers.get("Authorization") == "Bearer fake-key"
                if self.path == "/p/playground/v1/capabilities":
                    return self.respond(CAPABILITIES)
                if self.path == "/p/playground/v1/toolsets":
                    return self.respond({"data": owner.toolsets})
                if self.path == "/p/playground/v1/skills":
                    return self.respond({"data": [{"name": "playground-safety"}]})
                if self.path == "/p/playground/v1/runs/run_1":
                    owner.status_reads += 1
                    if owner.slow_status_reads > 0:
                        owner.slow_status_reads -= 1
                        time.sleep(0.4)
                    state = owner.status
                    try:
                        return self.respond(
                            {
                                "run_id": "run_1",
                                "status": state,
                                "output": "page task response",
                                "usage": {"output_tokens": owner.output_tokens},
                                "runtime": {"provider": "custom", "model": owner.served_model},
                                **({"error": owner.error} if owner.error else {}),
                            }
                        )
                    except OSError:  # the client gave up on a slow answer
                        return
                return self.respond({"error": "not found"}, 404)

            def do_POST(self):
                assert self.headers.get("Authorization") == "Bearer fake-key"
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path == "/p/playground/v1/runs":
                    owner.body = json.loads(body)
                    owner.started.set()
                    return self.respond({"run_id": "run_1", "status": "started"}, 202)
                if self.path == "/p/playground/v1/runs/run_1/stop":
                    owner.status = "cancelled"
                    return self.respond({"status": "stopping"})
                return self.respond({"error": "not found"}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/p/playground"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)


@pytest.fixture
def hermes_fake():
    fake = HermesFake()
    yield fake
    fake.close()


def gateway(fake, activity=None):
    return HermesGateway(Profile(PROFILE), activity or Activity(), fake.endpoint, "fake-key")


def test_hermes_live__v023_runs_api_uses_frozen_profile_and_model(hermes_fake):
    activity = Activity()
    activity.idle_sample(30)
    client = gateway(hermes_fake, activity)
    assert client.identity() == (client.profile.hash, client.models)
    client.begin("night-task:1", "Build the approved page", 100, __import__("time").monotonic() + 5)
    assert hermes_fake.started.wait(1)
    assert hermes_fake.body["model"] == "qwen3.6-35b-a3b"
    assert hermes_fake.body["provider"] == "custom"
    assert hermes_fake.body["model_options"]["reasoning"] == {"enabled": True}
    assert hermes_fake.body["session_id"] == "night-task:1"
    assert "playground-safety" in hermes_fake.body["instructions"]
    reply = None
    for _ in range(100):
        reply = client.poll("night-task:1")
        if reply:
            break
        __import__("time").sleep(0.01)
    assert reply.text == "page task response"
    assert reply.tokens == 4


def test_hermes_live__dflash2_selection_is_frozen_and_bound_to_gateway(hermes_fake):
    source = Profile(PROFILE)
    pascal = select_builder_profile(source, "pascal-35b")
    assert pascal.hash == source.hash
    selected = select_builder_profile(source, "dflash2-27b")
    tampered = select_builder_profile(source, "dflash2-27b")
    tampered.config["model"]["default"] = "qwen3.6-35b-a3b"
    with pytest.raises(ValueError, match="selected builder identity changed"):
        tampered.verify()
    hermes_fake.served_model = "qwen3.8:27b-dflash2-nvfp4-64k"
    assert source.config["model"]["default"] == "qwen3.6-35b-a3b"
    assert selected.hash != source.hash
    activity = Activity()
    activity.idle_sample(30)
    client = HermesGateway(selected, activity, hermes_fake.endpoint, "fake-key")
    assert client.identity() == (selected.hash, client.models)
    assert client.models[0][0] == "qwen3.8:27b-dflash2-nvfp4-64k"
    client.begin("night-task:27b", "Build the approved page", 100, __import__("time").monotonic() + 5)
    assert hermes_fake.started.wait(1)
    assert hermes_fake.body["model"] == "qwen3.8:27b-dflash2-nvfp4-64k"
    assert hermes_fake.body["model_options"]["reasoning"] == {"enabled": True}
    reply = None
    for _ in range(100):
        reply = client.poll("night-task:27b")
        if reply is not None:
            break
        time.sleep(0.01)
    assert reply.text == "page task response"

    now = datetime.now(timezone.utc)
    spec = Spec(
        "dflash2-attempt",
        "night",
        0,
        "synthetic",
        "Build",
        "playground",
        selected.hash,
        client.models,
        now,
        now + timedelta(hours=1),
    )
    approved = spec.binding()
    other_builder = HermesGateway(
        select_builder_profile(source, "pascal-35b"), activity, hermes_fake.endpoint, "fake-key"
    )
    assert (
        approved
        != replace(spec, profile_hash=other_builder.profile.hash, models=other_builder.models).binding()
    )


def test_hermes_live__enabled_toolset_refuses_profile(hermes_fake):
    hermes_fake.toolsets = [{"enabled": True, "tools": ["terminal"]}]
    client = gateway(hermes_fake)
    with pytest.raises(RuntimeError, match="enabled toolset"):
        client.identity()


def test_hermes_live__served_model_mismatch_is_rejected(hermes_fake):
    import time

    hermes_fake.served_model = "fallback-model"
    activity = Activity()
    activity.idle_sample(30)
    client = gateway(hermes_fake, activity)
    client.begin("night-task:1", "Build", 100, time.monotonic() + 5)
    assert hermes_fake.started.wait(1)
    with pytest.raises(RuntimeError, match="Hermes run failed"):
        for _ in range(100):
            result = client.poll("night-task:1")
            if result is not None:
                break
            time.sleep(0.01)


def test_hermes_live__local_token_cap_rejects_reported_overage(hermes_fake):
    import time

    hermes_fake.output_tokens = 101
    activity = Activity()
    activity.idle_sample(30)
    client = gateway(hermes_fake, activity)
    client.begin("night-task:1", "Build", 100, time.monotonic() + 5)
    assert hermes_fake.started.wait(1)
    with pytest.raises(RuntimeError, match="Hermes run failed"):
        for _ in range(100):
            result = client.poll("night-task:1")
            if result is not None:
                break
            time.sleep(0.01)


def test_hermes_live__builder_only_driver_applies_reply_through_page_tools():
    from playground.contracts import Reply

    spec = SimpleNamespace(
        review=None,
        limits=SimpleNamespace(reply_tokens=1000),
        brief="Make a small page",
        previous_errors=(),
        effective_settings=(),
    )
    seen = []
    attempt = SimpleNamespace(
        spec=spec,
        guard=SimpleNamespace(check=lambda **_: None),
        request=lambda *_, **__: Reply(
            "request:1", '{"read": [], "write": {"index.html": "<h1>Ready</h1>"}}', 12
        ),
        tool=lambda action: seen.append(action) or {"ok": True},
        check_page=lambda **_: {"checker_complete": True, "page": True},
        emit=lambda *_: None,
    )
    result = BuilderOnlyLoop().drive(attempt)
    assert result == ("passed", "code_checks_passed")
    assert len(seen) == 1
    assert seen[0].operation == "write"
    assert seen[0].path == "index.html"


def test_hermes_live__owned_stop_waits_for_terminal_receipt(hermes_fake):
    import time

    hermes_fake.status = "running"
    activity = Activity()
    activity.idle_sample(30)
    client = gateway(hermes_fake, activity)
    client.begin("night-task:1", "wait", 100, time.monotonic() + 5)
    assert hermes_fake.started.wait(1)
    until = time.monotonic() + 1
    while time.monotonic() < until and not client.pending["night-task:1"].run_id:
        time.sleep(0.01)
    until = time.monotonic() + 1.8
    while time.monotonic() < until and not client.cancel("night-task:1"):
        time.sleep(0.01)
    assert client.pending["night-task:1"].released.is_set()


def test_hermes_live__policy_requires_exact_admitted_night_attempt(tenant_rig, hermes_fake):
    tenant, _, _ = tenant_rig(rung=0)
    admitted, _ = tenant.prepare(["/usr/bin/false"])
    activity = Activity()
    client = gateway(hermes_fake, activity)
    admitted = replace(admitted, profile_hash=client.profile.hash, models=client.models)

    class LiveTenant:
        def admits_live(self, spec):
            return spec.binding() == admitted.binding()

        peak_gib = 30

        def memory(self):
            return tenant.memory()

        def priority(self):
            return tenant.priority()

    host = PriorityHost(LiveTenant(), activity)
    monitor = Monitor(activity)
    services = SimpleNamespace(gateway=client, host=host, activity_monitor=monitor, reviewer=None)
    assert policy(services, admitted)["mode"] == "hermes-night-live"
    from playground.gates import Stop

    with pytest.raises(Stop, match="p1_live_gateway_forbidden"):
        policy(services, replace(admitted, mode="day"))
    services.reviewer = object()
    with pytest.raises(Stop, match="p4r_live_reviewer_forbidden"):
        policy(services, admitted)


def test_hermes_live__parent_control_confirms_owned_stop_within_two_seconds(hermes_fake):
    import time

    hermes_fake.status = "running"
    activity = Activity()
    client = gateway(hermes_fake, activity)
    activity.idle_sample(30)
    client.begin("night-task:1", "wait", 100, time.monotonic() + 5)
    assert hermes_fake.started.wait(1)
    until = time.monotonic() + 1
    while time.monotonic() < until and not client.pending["night-task:1"].run_id:
        time.sleep(0.01)
    control = HermesControl(client)
    control.register("night-task:1")
    control.register_run("night-task:1", "run_1")
    started = time.monotonic()
    cleanup = control.finish(local_complete=True, started=started)
    assert cleanup["target_met"] is True
    assert cleanup["upstream_released"] is True
    assert cleanup["seconds"] <= 2


def test_nightshift__submit_writes_private_toml_with_playground_priority(tenant_rig, tmp_path):

    tenant, _, _ = tenant_rig(rung=0, peak_gib=30)
    root = tmp_path / "records"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    checkout = tmp_path / "nightshift"
    checkout.mkdir()
    config = checkout / "nightshift.toml"
    config.write_text("[nightshift]\n")
    captured = {}

    def fake_submit(command, **kwargs):
        captured["command"] = command
        captured["cwd"] = kwargs["cwd"]
        job = Path(command[3])
        captured["mode"] = job.stat().st_mode & 0o777
        captured["toml"] = job.read_text()
        return SimpleNamespace(returncode=0, stdout="queued fake job\n")

    admitted, output = tenant.submit(
        ["python3", "-m", "playground.runner"], root, checkout, config, runner=fake_submit
    )
    assert admitted.rung == 0
    assert output == "queued fake job\n"
    job = tomllib.loads(captured["toml"])["job"]
    assert job["priority"] == "playground"
    assert job["peak_gb"] == 30
    assert captured["mode"] == 0o600
    assert captured["command"][:3] == ["python3", "-m", "nightshift.submit"]
    assert captured["cwd"] == checkout
    assert not list(root.glob(".nightshift-*.toml"))


def poll_until_done(client, request_id, seconds=5):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        reply = client.poll(request_id)
        if reply is not None:
            return reply
        time.sleep(0.01)
    raise AssertionError("no reply")


def start(hermes_fake, deadline_seconds=5):
    activity = Activity()
    activity.idle_sample(30)
    client = gateway(hermes_fake, activity)
    client.begin("night-task:1", "Build", 100, time.monotonic() + deadline_seconds)
    return client


def test_hermes_live__status_read_times_out_once__same_run_completes(hermes_fake):
    """Catches: a healthy run reported failed because one status read missed the 250 ms timeout."""
    hermes_fake.slow_status_reads = 1
    client = start(hermes_fake)
    assert poll_until_done(client, "night-task:1").text == "page task response"
    assert hermes_fake.status_reads == 2  # the slow read, then one more read of the same run


def test_hermes_live__two_status_timeouts_in_a_row__run_fails_with_the_timeout_recorded(hermes_fake):
    """Catches: more than one extra read, and a failure that hides its TimeoutError cause."""
    hermes_fake.slow_status_reads = 2
    client = start(hermes_fake)
    with pytest.raises(HermesRunFailed, match="Hermes run failed") as failed:
        poll_until_done(client, "night-task:1")
    assert hermes_fake.status_reads == 2
    assert failed.value.evidence["cause_type"] == "TimeoutError"
    assert failed.value.evidence["cause_message"] == "timed out"
    assert failed.value.evidence["hermes_run_id"] == "run_1"
    assert "status_read_retries" not in failed.value.evidence
    assert "hermes_run_error" not in failed.value.evidence
    assert isinstance(failed.value.__cause__, TimeoutError)


def test_hermes_live__terminal_failed_status__keeps_hermes_error_and_is_not_retried(hermes_fake):
    """Catches: Hermes's returned error discarded for the generic text, or a failed run read twice."""
    hermes_fake.status = "failed"
    hermes_fake.error = "model server returned 500: context too long"
    client = start(hermes_fake)
    with pytest.raises(HermesRunFailed, match="Hermes run failed") as failed:
        poll_until_done(client, "night-task:1")
    assert hermes_fake.status_reads == 1
    evidence = failed.value.evidence
    assert evidence["hermes_run_error"] == "model server returned 500: context too long"
    assert evidence["hermes_run_status"] == "failed"
    assert evidence["cause_type"] == "HermesRunError"
    assert evidence["cause_message"] == "Hermes run did not complete"
    assert "status_read_retries" not in evidence


def test_hermes_live__completed_retry_after_deadline__is_rejected(hermes_fake, monkeypatch):
    """Catches: a completed retry result being published after the request deadline."""
    activity = Activity()
    activity.idle_sample(30)
    client = gateway(hermes_fake, activity)
    from playground.pascal import gateway as gateway_module

    clock_value = [time.monotonic()]

    class FakeTime:
        @staticmethod
        def monotonic():
            return clock_value[0]

    monkeypatch.setattr(gateway_module, "time", FakeTime)
    deadline = clock_value[0] + 0.35
    payload = client.request_payload("Build", 100, "night-task:1")
    original_exchange = client._exchange
    reads, retry_timeouts = 0, []

    def delayed_exchange(method, path, body=None, *, timeout=2.0, idempotency_key=None):
        nonlocal reads
        if method == "GET":
            reads += 1
            if reads == 1:
                time.sleep(0.26)
                clock_value[0] += 0.26
                raise TimeoutError("simulated first status timeout")
            retry_timeouts.append(timeout)
            time.sleep(0.4)
            clock_value[0] += 0.4
            return {
                "status": "completed",
                "runtime": {"provider": payload["provider"], "model": payload["model"]},
                "output": "late reply",
                "usage": {"output_tokens": 1},
            }
        return original_exchange(method, path, body, timeout=timeout, idempotency_key=idempotency_key)

    client._exchange = delayed_exchange
    client.begin("night-task:1", "Build", 100, deadline)
    with pytest.raises(HermesRunFailed) as failed:
        poll_until_done(client, "night-task:1")
    assert reads == 2
    assert 0 < retry_timeouts[0] < 0.25
    assert failed.value.evidence["cause_type"] == "TimeoutError"
    assert "status_read_retries" not in failed.value.evidence


def test_hermes_live__cancelled_after_a_timeout__is_not_retried(hermes_fake):
    """Catches: the extra read still running after cancellation was requested."""
    hermes_fake.slow_status_reads = 1
    client = start(hermes_fake)
    assert wait_until(lambda: hermes_fake.status_reads == 1)
    client.pending["night-task:1"].cancel_requested.set()
    pending = client.pending["night-task:1"]
    assert wait_until(pending.finished.is_set)
    assert hermes_fake.status_reads == 1
    client.pending["night-task:1"].thread.join(1)


def test_hermes_live__error_text_never_carries_the_api_key(hermes_fake):
    hermes_fake.status = "failed"
    hermes_fake.error = "upstream rejected Bearer fake-key"
    client = start(hermes_fake)
    with pytest.raises(HermesRunFailed) as failed:
        poll_until_done(client, "night-task:1")
    assert "fake-key" not in json.dumps(failed.value.evidence)


def wait_until(condition, seconds=2):
    until = time.monotonic() + seconds
    while time.monotonic() < until and not condition():
        time.sleep(0.01)
    return condition()
