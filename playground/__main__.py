"""Recover abandoned Playground records, score the P4R review arms, or run the live reviewer and pilot commands."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from . import first_run, pilot, reviewer_live
from .check_admission import check_pilot_admission
from .records import Records
from .scoring import score


def parser():
    top = argparse.ArgumentParser(description=__doc__)
    commands = top.add_subparsers(dest="command", required=True)
    for name in ("recover", "score"):
        sub = commands.add_parser(name)
        sub.add_argument(
            "--records", type=Path, required=True, help="private directory outside this repository"
        )
    canary = commands.add_parser("reviewer-canary", help="prove an Ollama cancellation stops inference")
    reviewer_live.add_arguments(canary)
    calibrate = commands.add_parser("reviewer-calibrate", help="run one reviewer calibration night")
    reviewer_live.add_arguments(calibrate)
    reviewer_live.add_calibrate_arguments(calibrate)
    arm = commands.add_parser("pilot-arm", help="run one diagnostician pilot arm as a night job")
    pilot.add_arm_arguments(arm)
    admission = commands.add_parser(
        "check-pilot-admission", help="replay pilot admission against a saved occupancy snapshot"
    )
    admission.add_argument("--snapshot", type=Path, required=True, help="saved Nightshift occupancy JSON")
    admission.add_argument("--arm", choices=("full", "single", "solo"), default="full")
    first = commands.add_parser(
        "check-pilot-first-run",
        help="daytime check of an arm's private Hermes gateway and first Runs API call, using a model stub",
    )
    first_run.add_arguments(first)
    jobs = commands.add_parser(
        "pilot-jobs", help="render, and optionally submit, one task's three pilot jobs"
    )
    pilot.add_jobs_arguments(jobs)
    return top


def main(argv=None, environment=None, *, runner=None):
    args = parser().parse_args(argv)
    if args.command == "check-pilot-admission":
        return check_pilot_admission(args.snapshot, args.arm)
    if args.command == "check-pilot-first-run":
        return first_run.main(args)
    if args.command.startswith("reviewer-"):
        return reviewer_live.main(args, environment)
    if args.command.startswith("pilot-"):
        return pilot.main(args, environment, **({"runner": runner} if runner else {}))
    records = Records(args.records, Path(__file__).resolve().parents[1])
    if args.command == "score":
        print(json.dumps(score(records.terminal(), records.calibration_signoffs()), indent=2))
        return 0
    print(json.dumps(records.recover(datetime.now(timezone.utc)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
