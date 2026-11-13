"""Recover abandoned Playground records, score the P4R review arms, or run the live reviewer commands."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from . import reviewer_live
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
    return top


def main(argv=None, environment=None):
    args = parser().parse_args(argv)
    if args.command.startswith("reviewer-"):
        return reviewer_live.main(args, environment)
    records = Records(args.records, Path(__file__).resolve().parents[1])
    if args.command == "score":
        print(json.dumps(score(records.terminal(), records.calibration_signoffs()), indent=2))
        return 0
    print(json.dumps(records.recover(datetime.now(timezone.utc)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
