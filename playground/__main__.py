"""Explicit offline demo and recovery commands. Nothing installs or schedules."""

import argparse
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .contracts import Approval, Request, Spec, Tool
from .fakes import FakeChecker, FakeClock, FakeGateway, FakeHost, FakeTools
from .records import Records
from .runner import Services, run_attempt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("demo", "recover"))
    parser.add_argument(
        "--records", type=Path, required=True, help="private directory outside this repository"
    )
    args = parser.parse_args()
    records = Records(args.records, Path(__file__).resolve().parents[1])
    if args.command == "recover":
        print(json.dumps(records.recover(datetime.now(timezone.utc)), indent=2))
        return
    # Fixed fake business time, fake approval, fake readings and no transport.
    now = datetime(2026, 11, 4, 15, tzinfo=timezone.utc)
    clock = FakeClock(now)
    spec = Spec(
        "demo-" + uuid.uuid4().hex,
        "day",
        0,
        "offline service demo",
        "No page building",
        "fake",
        "fake-profile-sha",
        (("fake-model", "fake-digest"),),
        now,
        now + timedelta(hours=1),
    )
    spec = replace(spec, approval=Approval("fake-" + spec.attempt_id, now, "captain", spec.binding()))
    services = Services(
        clock,
        FakeHost(clock),
        FakeGateway(clock, spec.profile_hash, spec.models),
        FakeTools(clock),
        FakeChecker(),
    )
    result = run_attempt(
        spec, (Request("fake prompt"), Tool("write", "example.txt", "offline")), services, records
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
