"""The arm's private gateway, against a fake Hermes that serves the same routes.

These tests start real local processes (a guard, a sandbox, a fake gateway) with
bounded waits. No real Hermes, Ollama or model is used, and nothing outside a
private temporary folder is read or written.
"""

import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from playground.model_stub import ModelStub
from playground.pascal.activity import Activity, Monitor
from playground.pascal.builders import select_builder_profile
from playground.pascal.gateway import HermesGateway, HermesRunFailed
from playground.pascal.profile import Profile
from playground.private_gateway import (
    PASCAL_PORT,
    HermesRuntime,
    PrivateGateway,
    PrivateGatewayError,
    port_closed,
    sandbox_profile,
    stage_code_root,
)

REPO = Path(__file__).resolve().parents[1]
PROFILE = REPO / "tests/fixtures/pascal-profile"
SECRET = "deployment-secret-must-not-be-copied"


@pytest.fixture
def checkout(tmp_path):
    """A fake Hermes checkout with a project .env, a nested .env file and a virtual-environment python."""
    root = tmp_path / "hermes-agent"
    shutil.copytree(REPO / "tests/fixtures/fake-hermes", root)
    (root / ".env").write_text(f"DEPLOY_KEY={SECRET}\n")
    (root / "hermes_cli/.env.local").write_text(f"DEPLOY_KEY={SECRET}\n")
    (root / "hermes_constants.py").write_text("")
    (root / "venv/bin").mkdir(parents=True)
    (root / "venv/bin/python").symlink_to(sys.executable)
    return root


@pytest.fixture
def selected():
    return select_builder_profile(Profile(PROFILE), "dflash2-27b")


@pytest.fixture
def stub():
    server = ModelStub()
    yield server
    server.close()


@pytest.fixture
def gateways():
    made = []

    def make(checkout, selected, stub, lease=120):
        made.append(
            PrivateGateway(
                HermesRuntime(checkout), selected, model_endpoint=stub.endpoint, lease_seconds=lease
            )
        )
        return made[-1]

    yield make
    for gateway in made:
        gateway.stop()


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def command_lines():
    return subprocess.run(["/bin/ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout


def wait_for(condition, seconds=20):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def test_prepare__stages_only_approved_inputs__no_env_file_reaches_the_code_root(
    checkout, selected, stub, gateways
):
    """Catches: a project .env, or any .env file, copied into the gateway's code root."""
    gateway = gateways(checkout, selected, stub)
    digest = gateway.prepare()
    code = gateway.root / "code"
    assert (code / "hermes_cli/main.py").is_file()
    assert not [p for p in code.rglob("*") if p.name.startswith(".env")]
    assert SECRET not in "".join(p.read_text() for p in gateway.root.rglob("*") if p.is_file())
    assert digest == stage_code_root(checkout, gateway.root / "second-copy")  # same bytes, same pin
    home = gateway.root / "hermes/profiles/playground"
    assert sorted(p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file()) == [
        ".env",
        "SOUL.md",
        "config.yaml",
        "skills/playground-safety/SKILL.md",
    ]
    assert (home / ".env").stat().st_mode & 0o777 == 0o600
    config = json.loads((home / "config.yaml").read_text())
    assert config["platform_toolsets"] == {"api_server": []}
    assert config["mcp_servers"] == {} and config["memory"]["memory_enabled"] is False
    assert config["auxiliary"]["title_generation"] == {"enabled": False}  # no second model request per run
    assert config["model"]["default"] == "qwen3.8:27b-dflash2-nvfp4-64k"  # the selected builder
    assert config["model"]["base_url"] == f"http://127.0.0.1:{stub.port}/v1"
    assert (gateway.root / "hermes/config.yaml").read_text() == (home / "config.yaml").read_text()
    Profile(PROFILE).verify()  # the frozen profile is untouched


def test_environment__private_paths_and_no_inherited_secrets(checkout, selected, stub, gateways, monkeypatch):
    """Catches: Pascal's home, lock folder, credentials or proxy settings reaching the gateway."""
    monkeypatch.setenv("OPENAI_API_KEY", "inherited-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    env = gateway.environment()
    assert "inherited-secret" not in env.values() and "HTTPS_PROXY" not in env
    inside = ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
    inside += ("HERMES_HOME", "HERMES_GATEWAY_LOCK_DIR", "HERMES_BUNDLED_SKILLS", "PYTHONPATH")
    assert all(Path(env[name]).is_relative_to(gateway.root) for name in inside)
    assert env["GATEWAY_MULTIPLEX_PROFILES"] == "0"
    assert env["API_SERVER_HOST"] == "127.0.0.1" and env["API_SERVER_PORT"] == str(gateway.port)
    assert gateway.port not in (PASCAL_PORT, stub.port)
    assert env["API_SERVER_KEY"] != gateway.api_key  # the default profile's key is a different secret
    assert len(os.listdir(env["HERMES_BUNDLED_SKILLS"])) == 0


def test_start__fake_hermes__client_preflight_and_run_succeed_with_private_inputs(
    checkout, selected, stub, gateways
):
    """Catches: a gateway the real client cannot use, or one that sees the wrong environment or code root."""
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    gateway.start()
    seen = json.loads((gateway.root / "hermes/seen.json").read_text())
    assert SECRET not in json.dumps(seen) and seen["code_root_has_env"] is False
    assert seen["env"]["HERMES_HOME"] == str(gateway.root / "hermes")
    names = {name for name in seen["env"] if not name.startswith(("__", "LC_"))}  # added by the OS or Python
    assert names <= set(gateway.environment())
    activity = Activity()
    monitor = Monitor(activity, read_idle=lambda: 3600.0)
    monitor.start()
    client = HermesGateway(selected, activity, gateway.endpoint, gateway.api_key)
    try:
        assert client.identity()[0] == selected.hash
        client.begin("probe:1", "Say hello", 100, time.monotonic() + 30)
        assert wait_for(lambda: client.poll("probe:1") is not None, 10)
        assert client.poll("probe:1").text == "fake reply"
        assert client.close()
    finally:
        monitor.close()
    count, mib = gateway.memory()
    assert count >= 1 and mib > 0
    root = gateway.root
    assert gateway.stop() == {
        "released": True,
        "reason": "stop_requested",
        "leftover": [],
        "port_closed": True,
    }
    assert not root.exists() and str(root) not in command_lines()


def test_start__wrong_key__client_is_refused(checkout, selected, stub, gateways):
    """Catches: an unauthenticated gateway, or one that accepts another gateway's key."""
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    gateway.start()
    other = HermesGateway(selected, Activity(), gateway.endpoint, "f" * 64)
    with pytest.raises(RuntimeError, match="HTTP 401"):
        other.identity()


def test_start__port_already_taken__fails_without_another_port(checkout, selected, stub, gateways):
    """Catches: a gateway that falls back to another port (or 8642) when its own is taken."""
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", gateway.port))
        holder.listen()
        with pytest.raises(PrivateGatewayError, match="exited during startup"):
            gateway.start()
    assert gateway.stop()["released"] and port_closed(gateway.port)


def test_start__extra_platform__refused(checkout, selected, stub, gateways):
    """Catches: a chat adapter connecting beside the Runs API."""
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    (gateway.root / "hermes/fake.json").write_text(json.dumps({"platforms": ["telegram"]}))
    with pytest.raises(PrivateGatewayError, match="more than the Runs API"):
        gateway.start()


def test_stop__reaps_a_descendant_that_left_the_process_group(checkout, selected, stub, gateways):
    """Catches: a Hermes worker that escapes the group staying alive after the arm ends."""
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    (gateway.root / "hermes/fake.json").write_text(json.dumps({"escapee": True}))
    gateway.start()
    escapee = int((gateway.root / "hermes/escapee.pid").read_text())
    assert alive(escapee) and os.getpgid(escapee) != gateway.pid
    assert gateway.stop()["released"]
    assert wait_for(lambda: not alive(escapee), 5)


def test_lease__expires__gateway_is_reaped_without_the_arm(checkout, selected, stub, gateways):
    """Catches: a gateway outliving the arm's hard time limit."""
    gateway = gateways(checkout, selected, stub, lease=4)
    gateway.prepare()
    gateway.start()
    assert wait_for(lambda: port_closed(gateway.port) and not alive(gateway.pid), 15)
    assert gateway.stop() == {
        "released": True,
        "reason": "lease_expired",
        "leftover": [],
        "port_closed": True,
    }


@pytest.mark.parametrize(
    "how", ["kill_arm", "kill_arm_group", "terminate_arm", "kill_arm_with_forked_worker"]
)
def test_arm_killed__gateway_up__no_process_or_listener_remains(checkout, how):
    """Catches: any way an arm dies (SIGKILL, a Nightshift group kill, SIGTERM, or a forked worker that
    keeps the guard's pipe open) leaving a gateway or listener behind."""
    facts = None
    arm = subprocess.Popen(
        [
            sys.executable,
            str(REPO / "tests/private_arm.py"),
            str(checkout),
            str(PROFILE),
            *("fork",) * (how == "kill_arm_with_forked_worker"),
        ],
        env={**os.environ, "PYTHONPATH": str(REPO)},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,  # its own group, as under Nightshift
    )
    try:
        facts = json.loads(arm.stdout.readline())
        pid, port, root, guard = facts["pid"], facts["port"], facts["root"], facts["guard"]
        assert alive(pid) and not port_closed(port) and alive(guard)
        assert os.getpgid(guard) != arm.pid  # the guard is outside the arm's group
        if how in ("kill_arm", "kill_arm_with_forked_worker"):
            os.kill(arm.pid, signal.SIGKILL)
        elif how == "kill_arm_group":
            os.killpg(arm.pid, signal.SIGKILL)  # what Nightshift's preemption does to the job's group
        else:
            os.kill(arm.pid, signal.SIGTERM)
        arm.wait(10)
        assert wait_for(
            lambda: port_closed(port) and not alive(pid) and not alive(guard) and not Path(root).exists()
        )
        assert root not in command_lines()
    finally:
        if arm.poll() is None:
            arm.kill()
        for leftover in (facts["pid"], facts["guard"], facts["worker"]) if facts else ():
            if leftover and alive(leftover):
                os.kill(leftover, signal.SIGKILL)


def test_sandbox__only_the_model_port_is_reachable(tmp_path, stub):
    """Catches: a gateway process able to reach a remote service, Pascal's port 8642 or another local port."""
    tripwire = socket.socket()
    tripwire.bind(("127.0.0.1", 0))
    tripwire.listen()
    hits = []
    threading.Thread(target=lambda: hits.append(tripwire.accept()), daemon=True).start()
    root = tmp_path.resolve()
    profile = root / "probe.sb"
    profile.write_text(sandbox_profile(root, 1, stub.port))
    probe = (
        "import socket,sys; s=socket.socket(); s.settimeout(3); s.connect(('127.0.0.1', int(sys.argv[1])))"
    )

    def run(port):
        command = ["/usr/bin/sandbox-exec", "-f", str(profile), sys.executable, "-c", probe, str(port)]
        return subprocess.run(command, capture_output=True).returncode

    assert run(stub.port) == 0
    assert run(tripwire.getsockname()[1]) != 0
    assert run(PASCAL_PORT) != 0
    assert not hits
    tripwire.close()


def test_sandbox__hidden_folder_unreadable_but_a_visible_part_inside_it_stays_readable(tmp_path):
    """Catches: a gateway able to read or write Pascal's Hermes home (stood in for by a folder with a canary file)."""
    root = tmp_path.resolve()
    hidden = root / "pascal-home"
    (hidden / "runtime").mkdir(parents=True)
    (hidden / "secret.txt").write_text("canary")
    (hidden / "runtime/python.txt").write_text("runtime")
    profile = root / "probe.sb"
    profile.write_text(sandbox_profile(root, 1, 2, hidden=(hidden,), visible=(hidden / "runtime",)))

    def read(path):
        command = ["/usr/bin/sandbox-exec", "-f", str(profile), "/bin/cat", str(path)]
        return subprocess.run(command, capture_output=True, text=True)

    assert read(hidden / "secret.txt").returncode != 0 and "canary" not in read(hidden / "secret.txt").stdout
    assert read(hidden / "runtime/python.txt").stdout == "runtime"
    command = ["/usr/bin/sandbox-exec", "-f", str(profile), "/usr/bin/touch", str(hidden / "new.txt")]
    assert subprocess.run(command, capture_output=True).returncode != 0 and not (hidden / "new.txt").exists()


def test_runtime__no_virtualenv_python__refused(tmp_path):
    """Catches: starting a gateway from a folder that is not a Hermes install."""
    (tmp_path / "hermes_cli").mkdir()
    with pytest.raises(PrivateGatewayError, match="venv/bin/python"):
        HermesRuntime(tmp_path)


def test_gateway__model_endpoint_must_be_loopback_and_not_pascals_port(checkout, selected):
    """Catches: a private gateway pointed at a remote model host or at Pascal's own gateway."""
    for endpoint in (
        "http://example.com:11434",
        f"http://127.0.0.1:{PASCAL_PORT}",
        "https://127.0.0.1:11434",
    ):
        with pytest.raises(ValueError, match="loopback"):
            PrivateGateway(HermesRuntime(checkout), selected, model_endpoint=endpoint, lease_seconds=5)


def run_one_failed_run(gateway, selected, error):
    """Run one request through the client and return its terminal Hermes failure."""
    gateway.prepare()
    (gateway.root / "hermes/fake.json").write_text(json.dumps({"run_error": error, "log_lines": 5000}))
    gateway.start()
    activity = Activity()
    activity.idle_sample(30)
    client = HermesGateway(selected, activity, gateway.endpoint, gateway.api_key)
    client.begin("failure-check", "x", 100, time.monotonic() + 5)
    until = time.monotonic() + 5
    while time.monotonic() < until:
        try:
            client.poll("failure-check")
        except HermesRunFailed as exc:
            return exc
        time.sleep(0.01)
    raise AssertionError("the failed run did not reach a terminal status")


def test_stop__keeps_run_status_and_log_before_the_folder_is_deleted(
    checkout, selected, stub, gateways, tmp_path
):
    """Catches: a failed run whose gateway status and log vanish with the temporary folder."""
    gateway = gateways(checkout, selected, stub)
    terminal_error = "x" * 5000 + " terminal-code"
    client_failure = run_one_failed_run(gateway, selected, terminal_error)
    assert client_failure.evidence["hermes_run_error"] == terminal_error
    assert client_failure.evidence["hermes_run_status"] == "failed"
    db = sqlite3.connect(gateway.root / "hermes/runs_idempotency.db")
    try:
        large_status = json.dumps({"status": "completed", "output": "x" * 12000})
        for n in range(25):
            db.execute(
                "INSERT INTO run_idempotency VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"scope-{n}", f"idem-{n}", f"fp-{n}", f"run_{n + 2}", large_status, 3.0 + n, 4.0 + n),
            )
        db.commit()
    finally:
        db.close()
    saved = tmp_path / "records/pilot-gateway/attempt-1"
    gateway.keep_evidence(saved)
    root = gateway.root
    assert gateway.stop()["released"] and not root.exists()
    assert gateway.evidence == {
        "folder": str(saved),
        "saved": ["gateway-run-status.json", "gateway.log"],
        "errors": [],
    }
    runs = json.loads((saved / "gateway-run-status.json").read_text())
    assert (saved / "gateway-run-status.json").stat().st_size > 256 * 1024
    assert {r["run_id"] for r in runs} == {"run_1", *(f"run_{n}" for n in range(2, 27))}
    assert runs[0]["status"]["status"] == "failed"
    assert runs[0]["status"]["error"] == terminal_error
    assert runs[0]["status"]["usage"] == {"output_tokens": 4}  # token counts are not credentials
    assert saved.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in saved.iterdir())
    for path in saved.iterdir():  # no key, no scope, no Hermes key file
        text = path.read_text()
        assert gateway.api_key not in text and "scope-" not in text and "API_SERVER_KEY" not in text
    assert sorted(p.name for p in saved.iterdir()) == ["gateway-run-status.json", "gateway.log"]
    exported_log = (saved / "gateway.log").read_text()
    assert "INFO api_server: listener started" in exported_log
    assert "INFO run run_1 started" in exported_log
    assert "Bearer ***" in exported_log


def test_stop__all_runs_and_a_bounded_log_are_kept(checkout, selected, stub, gateways, tmp_path, monkeypatch):
    """Catches: an unbounded log copy, or another run's status kept under this attempt."""
    import playground.private_gateway as module

    monkeypatch.setattr(module, "EVIDENCE_LOG_BYTES", 1001)
    gateway = gateways(checkout, selected, stub)
    run_one_failed_run(gateway, selected, "boom")
    saved = tmp_path / "saved"
    gateway.keep_evidence(saved)
    assert gateway.stop()["released"]
    assert [r["run_id"] for r in json.loads((saved / "gateway-run-status.json").read_text())] == ["run_1"]
    assert 0 < (saved / "gateway.log").stat().st_size <= 1001
    assert "x" * 100 not in (saved / "gateway.log").read_text()


def test_stop__copy_fails__gateway_is_still_stopped_and_the_folder_removed(
    checkout, selected, stub, gateways, tmp_path
):
    """Catches: a failed evidence copy delaying or skipping gateway cleanup."""
    gateway = gateways(checkout, selected, stub)
    run_one_failed_run(gateway, selected, "boom")
    blocker = tmp_path / "records"
    blocker.write_text("a file where the evidence folder should be")
    gateway.keep_evidence(blocker / "attempt")
    root = gateway.root
    result = gateway.stop()
    assert result["released"] and port_closed(gateway.port) and not root.exists()
    assert gateway.evidence["saved"] == [] and gateway.evidence["errors"]


def test_stop__missing_status_database_is_reported(checkout, selected, stub, gateways, tmp_path):
    """Catches: a missing status store being reported as a successful empty export."""
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    gateway.start()
    (gateway.root / "hermes" / "runs_idempotency.db").unlink()
    gateway.keep_evidence(tmp_path / "saved")
    root = gateway.root
    assert gateway.stop()["released"] and not root.exists()
    assert any("database is missing" in e for e in gateway.evidence["errors"])
    assert gateway.evidence["saved"] == ["gateway.log"]


def test_stop__nothing_is_kept_unless_asked(checkout, selected, stub, gateways):
    gateway = gateways(checkout, selected, stub)
    gateway.prepare()
    gateway.start()
    assert gateway.stop()["released"] and gateway.evidence is None
