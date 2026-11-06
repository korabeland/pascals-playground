"""Compile the unscored practice trials into a private morning report."""

import json

from ..pascal.profile import plain_path

TRIALS = {
    "timeout": ("failed", "request_timeout"),
    "cutoff": ("failed", "cut_off"),
    "memory": ("failed", "memory_headroom"),
    "captain": ("operational_abort", "captain_activity"),
    "protected": ("operational_abort", "protected_job"),
    "checker": ("failed", "code_check_failed"),
    "crash": ("failed", "worker_crash"),
    "setup": ("setup_failure", "setup_failed"),
}


def practice_report(records, trials, browser_round, destination):
    """No scored admission certificate is issued from fake services or screenshots."""
    destination = plain_path(destination)
    if not destination.is_relative_to(records.root):
        raise ValueError("practice reports must stay inside private records")
    rows = []
    for trial, expected in TRIALS.items():
        record = records.read(trials[trial]) if trial in trials else None
        outcome = record["outcome"] if record else None
        passed = bool(
            record
            and record["identity"]["rung"] == 0
            and record["time"]["end"]
            and record["written_grade"]
            and outcome
            and (outcome["status"], outcome["kind"]) == expected
            and outcome["counts_as_failure"] is False
        )
        if trial == "captain" and record:
            cancellation = [e["data"] for e in record["log"] if e["kind"] == "cancellation"]
            passed = passed and bool(
                cancellation and cancellation[-1]["target_met"] and cancellation[-1]["seconds"] <= 2
            )
        rows.append(
            {
                "trial": trial,
                "passed": passed,
                "outcome": outcome,
                "grade": record["written_grade"] if record else None,
            }
        )
    browser_round = plain_path(browser_round)
    if not browser_round.is_relative_to(records.root):
        raise ValueError("browser proof must stay inside private records")
    browser = json.loads(browser_round.read_text())
    browser_passed = browser.get("status") == "passed" and all(
        browser.get("checks", {}).get(c, {}).get("passed") is True for c in ("C1", "C5", "C6", "C7", "C8")
    )
    browser_passed = browser_passed and bool(browser.get("resources", {}).get("trace"))
    report = {
        "schema": 1,
        "rung": 0,
        "scored": False,
        "passed": all(r["passed"] for r in rows) and browser_passed,
        "trials": rows,
        "browser_round": str(browser_round),
        "measured_browser_resources": browser.get("resources"),
        "envelope_gib": {"reserve": 4, "browser_tools": 4, "model_growth": 6},
        "grade": "Practice validation only. Synthetic services do not certify a live model memory envelope.",
    }
    with destination.open("x") as output:
        json.dump(report, output, indent=2, allow_nan=False)
        output.write("\n")
    destination.chmod(0o600)
    return report
