import json
import subprocess
from types import SimpleNamespace

import pytest

from playground.nightshift import OWNERS, ProtectedJob, ScheduleState, read_schedule


def snapshot(**changes):
    value = {
        "at": 100.0,
        "owners": sorted(OWNERS),
        "known": True,
        "captain_pending": False,
        "captain_active": False,
        "dawn_ok": True,
        "phase": "NIGHT",
        "jobs": [{"owner": "launchd", "name": "backup", "active": False, "starts_in_seconds": 30}],
    }
    value.update(changes)
    return value


def command_result(payload, code=0):
    return SimpleNamespace(returncode=code, stdout=payload, stderr="")


def test_schedule_reader__maps_collector_snapshot_from_explicit_checkout(tmp_path):
    calls = []

    def runner(args, **kwargs):
        calls.append((args, kwargs))
        return command_result(json.dumps(snapshot()))

    state = read_schedule(tmp_path, runner=runner, monotonic=lambda: 101)

    assert state == ScheduleState(
        at=100,
        owners=OWNERS,
        known=True,
        dawn_ok=True,
        phase="NIGHT",
        jobs=(ProtectedJob("launchd", "backup", False, 30),),
    )
    assert calls[0][0] == ["python3", "-m", "nightshift.occupancy"]
    assert calls[0][1]["cwd"] == tmp_path
    assert calls[0][1]["timeout"] == 4


@pytest.mark.parametrize(
    "result",
    [
        lambda: (_ for _ in ()).throw(FileNotFoundError()),
        lambda: command_result("{}", code=2),
        lambda: command_result("not json"),
        lambda: command_result(json.dumps(snapshot(extra=True))),
        lambda: command_result(json.dumps(snapshot(jobs=[{"owner": "launchd"}]))),
        lambda: command_result(json.dumps(snapshot(owners=["nightshift"]))),
        lambda: (_ for _ in ()).throw(subprocess.TimeoutExpired("python3", 4)),
    ],
)
def test_schedule_reader__any_command_or_contract_failure_is_unknown(tmp_path, result):
    def runner(*args, **kwargs):
        return result()

    state = read_schedule(tmp_path, runner=runner, monotonic=lambda: 101)

    assert state.known is False
    assert state.owners == frozenset()


def test_schedule_reader__missing_checkout_does_not_guess_a_path(monkeypatch):
    monkeypatch.delenv("PLAYGROUND_NIGHTSHIFT_CHECKOUT", raising=False)

    state = read_schedule(monotonic=lambda: 101)

    assert not state.known
    assert state.owners == frozenset()


def test_tenant__defaults_to_reader_when_schedule_is_not_injected(tenant_rig, monkeypatch):
    from playground.nightshift import Tenant

    monkeypatch.delenv("PLAYGROUND_NIGHTSHIFT_CHECKOUT", raising=False)
    injected, _, _ = tenant_rig()
    tenant = Tenant(
        injected.clock,
        injected.host,
        injected.rules,
        spec=injected.spec,
        peak_gib=2,
    )

    assert tenant.schedule().known is False
