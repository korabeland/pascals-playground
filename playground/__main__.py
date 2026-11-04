"""Recover abandoned Playground records."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .records import Records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("recover",))
    parser.add_argument(
        "--records", type=Path, required=True, help="private directory outside this repository"
    )
    args = parser.parse_args()
    records = Records(args.records, Path(__file__).resolve().parents[1])
    print(json.dumps(records.recover(datetime.now(timezone.utc)), indent=2))


if __name__ == "__main__":
    main()
