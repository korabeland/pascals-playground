"""Recover abandoned Playground records, or score the P4R review arms."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .records import Records
from .scoring import score


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("recover", "score"))
    parser.add_argument(
        "--records", type=Path, required=True, help="private directory outside this repository"
    )
    args = parser.parse_args()
    records = Records(args.records, Path(__file__).resolve().parents[1])
    if args.command == "score":
        print(json.dumps(score(records.terminal(), records.calibration_signoffs()), indent=2))
        return
    print(json.dumps(records.recover(datetime.now(timezone.utc)), indent=2))


if __name__ == "__main__":
    main()
