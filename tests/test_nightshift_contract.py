"""Opt-in read-only compatibility proof against a real Nightshift checkout.

Only code is imported. All configured state and residency are synthetic.
The normal suite skips this external-checkout test explicitly.
"""

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from playground.nightshift import NightshiftRules, job_toml


@pytest.mark.skipif(
    not os.environ.get("PLAYGROUND_NIGHTSHIFT_CHECKOUT"), reason="external Nightshift checkout opt-in"
)
def test_nightshift__actual_submission_and_live_admission__synthetic_state_only(
    tenant_rig, tmp_path, monkeypatch
):
    checkout = Path(os.environ["PLAYGROUND_NIGHTSHIFT_CHECKOUT"]).resolve(strict=True)
    monkeypatch.syspath_prepend(str(checkout))
    tenant, clock, _ = tenant_rig()
    paths = SimpleNamespace(
        phase_file=tmp_path / "phase.json",
        heartbeats_dir=tmp_path,
        stop_admitting_file=tmp_path / "stop.json",
    )
    paths.phase_file.write_text(json.dumps({"phase": "NIGHT", "valid_until": tenant.deadline.isoformat()}))
    (tmp_path / "watchdog.json").write_text(json.dumps({"timestamp": clock.now().isoformat()}))
    config_values = {
        "models.aux": "fake-aux:latest",
        "budget.total_gb": 48,
        "budget.headroom_gb": 4,
        "budget.aux_reservation_gb": 9,
        "window.timezone": "America/New_York",
    }
    config = SimpleNamespace(paths=paths, require=config_values.__getitem__)

    class FakeClient:
        aux = 12

        def resident_models(self):
            return [SimpleNamespace(name="fake-aux:latest", digest="aux", size_vram_gb=self.aux)]

    client = FakeClient()
    rules = NightshiftRules(config, clock, client)
    assert Path(rules.inbox.__file__).resolve().is_relative_to(checkout)
    tenant.rules = rules
    _, data = tenant.prepare(["/usr/bin/false"])
    assert data["job"]["project"] == "pascals-playground"
    assert data["job"]["on_preempt"] == "kill-safe"
    # The real validator accepts this exact job, including inline command and
    # every field, and rejects unsupported priority and a peak above live fit.
    rules.validate(data, "contract", 32)
    source = tmp_path / "playground-job.toml"
    source.write_text(job_toml(data))
    assert rules.validate(rules.inbox.parse_file(source), "contract", 32) == data["job"]
    with pytest.raises(rules.inbox.SubmissionError):
        rules.validate({"job": dict(data["job"], priority="low")}, "contract", 32)
    with pytest.raises(rules.inbox.SubmissionError):
        rules.validate({"job": dict(data["job"], peak_gb=33)}, "contract", 32)
    inputs = rules.gather(data["job"], tenant.deadline)
    assert inputs.available_gb() == 32
    assert rules.evaluate(inputs).admitted
    assert not rules.evaluate(replace(inputs, watchdog_fresh=False)).admitted
    assert not rules.evaluate(replace(inputs, stop_admitting=True)).admitted
    assert not rules.evaluate(replace(inputs, minutes_to_vacate=0)).admitted
    client.aux = 43
    assert not tenant.priority().night_admitted
