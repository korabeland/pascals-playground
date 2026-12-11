"""The daytime first-call check, against the fake Hermes and a model stub. Nothing outside a private temporary folder is touched."""

import json
import multiprocessing.util
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from playground.__main__ import main as cli
from playground.first_run import record_connections
from playground.private_gateway import PASCAL_PORT

REPO = Path(__file__).resolve().parents[1]
PROFILE = REPO / "tests/fixtures/pascal-profile"


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "hermes-agent"
    shutil.copytree(REPO / "tests/fixtures/fake-hermes", root)
    (root / "hermes_constants.py").write_text("")
    (root / "venv/bin").mkdir(parents=True)
    (root / "venv/bin/python").symlink_to(sys.executable)
    return root


@pytest.fixture
def scratch(monkeypatch):
    """A short temporary folder: the gateway's socket path must fit macOS's 104-byte limit."""
    multiprocessing.util.get_temp_dir()  # make its folder now, so it is not made inside ours
    folder = Path(tempfile.mkdtemp(prefix="pgt-", dir="/tmp")).resolve()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def run_check(checkout, capsys, arm="solo"):
    code = cli(
        [
            "check-pilot-first-run",
            "--arm",
            arm,
            "--profile-source",
            str(PROFILE),
            "--hermes-checkout",
            str(checkout),
        ]
    )
    return code, capsys.readouterr().out.splitlines()


def processes_using(folder):
    out = subprocess.run(["/bin/ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout
    return str(folder) in out


def test_first_run__fake_hermes__passes_and_leaves_nothing_behind(checkout, scratch, capsys, monkeypatch):
    """Catches: a check that cannot start, submit or stop its gateway, or that touches launchd or port 8642."""
    spawned = []
    real_init = subprocess.Popen.__init__

    def spy(self, args, *rest, **options):
        spawned.append(" ".join(map(str, args)) if isinstance(args, (list, tuple)) else str(args))
        real_init(self, args, *rest, **options)

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    code, lines = run_check(checkout, capsys)
    assert code == 0, lines
    assert lines[0].startswith("PASS solo: private Runs API accepted one run (run_1)")
    assert f"port {PASCAL_PORT} never contacted" in lines[0] and "gateway stopped, port closed" in lines[0]
    assert lines[1].startswith("memory: gateway process tree") and "MiB idle" in lines[1]
    assert not any("launchctl" in command for command in spawned)
    assert list(scratch.iterdir()) == [] and not processes_using(scratch)


@pytest.mark.parametrize("arm", ["single", "full"])
def test_first_run__every_arm_name__accepted(checkout, scratch, capsys, arm):
    code, lines = run_check(checkout, capsys, arm)
    assert code == 0 and lines[0].startswith(f"PASS {arm}:")


def test_first_run__gateway_will_not_start__fails_naming_the_stage_and_cleans_up(checkout, scratch, capsys):
    """Catches: the December 10 failure (no gateway to call) reported as a pass or without its stage."""
    (checkout / "hermes_cli/fake.json").write_text(json.dumps({"startup_exit": 3}))
    code, lines = run_check(checkout, capsys)
    assert code == 1
    assert lines[0].startswith("FAIL solo: private gateway start: gateway exited during startup")
    assert lines[0].endswith("gateway stopped, port closed, no process left")
    assert list(scratch.iterdir()) == [] and not processes_using(scratch)


def test_first_run__enabled_toolset__fails_the_clients_own_preflight(checkout, scratch, capsys):
    """Catches: a gateway that exposes tools passing the check because the preflight was skipped."""
    (checkout / "hermes_cli/fake.json").write_text(json.dumps({"toolset_enabled": True}))
    code, lines = run_check(checkout, capsys)
    assert code == 1 and "client preflight" in lines[0] and "enabled toolset" in lines[0]
    assert list(scratch.iterdir()) == []


def test_record_connections__sees_a_connection_to_pascals_port():
    """Catches: a recorder that would miss a client connecting to Pascal's gateway port, even if refused."""
    with record_connections() as seen:
        with socket.socket() as probe:
            probe.settimeout(0.2)
            probe.connect_ex(("127.0.0.1", PASCAL_PORT))
    assert ("127.0.0.1", PASCAL_PORT) in seen


def test_first_run__missing_settings__refused(capsys, monkeypatch):
    monkeypatch.delenv("PLAYGROUND_PROFILE_SOURCE", raising=False)
    monkeypatch.delenv("PLAYGROUND_HERMES_CHECKOUT", raising=False)
    with pytest.raises(SystemExit, match="--profile-source"):
        cli(["check-pilot-first-run", "--arm", "solo"])
