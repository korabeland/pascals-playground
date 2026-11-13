"""Private end-of-run summaries and a fixed Playground-only evals export."""

from __future__ import annotations

import csv
import fcntl
import json
import os
import stat


def summary(record):
    return {
        "schema": 1,
        "project": "pascals-playground",
        "attempt_id": record["identity"]["attempt_id"],
        "rung": record["identity"]["rung"],
        "mode": record["identity"]["mode"],
        "outcome": record["outcome"],
        "grade": record["written_grade"],
        "checker": record["checker"],
        "start": record["time"]["start"],
        "end": record["time"]["end"],
        "resources": {
            key: record["resources"][key]
            for key in ("requests", "tool_calls", "elapsed_seconds", "peak_own_gib", "peak_tool_gib")
        },
        "approval": record["approval"],
        "model_and_profile": record["model_and_profile"],
        **({"review": review_summary(record["review"])} if record.get("review") else {}),
    }


def review_summary(review):
    """Arm, reviewer identity, each role's allowance and the per-round log."""
    calibration = review.get("calibration")
    return {
        "arm": review["arm"],
        "mode": review.get("mode", {}).get("mode", "unrecorded"),
        "reviewer_models": review["reviewer_models"],
        "reviewer_profile_hash": review["reviewer_profile_hash"],
        "comparison_reviewer_models": review.get("comparison_reviewer_models", ()),
        "comparison_reviewer_profile_hash": review.get("comparison_reviewer_profile_hash"),
        "allowances": review["allowances"],
        "shared_elapsed_limit_seconds": review["shared_elapsed_limit_seconds"],
        "rounds": len(review["rounds"]),
        "stop": review["stop"],
        "round_log": [
            {
                key: item.get(key)
                for key in ("round", "changed", "failed", "fixed", "broke", "skills_opened", "tools_called")
            }
            | {"reviewer_status": (item.get("reviewer") or {}).get("status")}
            for item in review["rounds"]
        ],
        "calibration": None
        if calibration is None
        else {
            "label": calibration.get("score_kind", "automatic_word_match"),
            "trust_decision": False,
            **{k: calibration[k] for k in ("caught", "of", "bar", "passed")},
        },
    }


# Evals' wide CSV vocabulary, deliberately owned here with no import of its
# writer or its default path. Unknown measurements remain empty.
EVAL_COLUMNS = (
    "run_id",
    "timestamp",
    "model_tag",
    "model_digest",
    "backend_type",
    "backend_name",
    "harness",
    "harness_version",
    "task_pack",
    "task_pack_version",
    "task",
    "repetition_index",
    "context_length",
    "temperature",
    "thinking",
    "seed",
    "suite_commit",
    "sampling_params",
    "status",
    "failure_reason",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "wall_time_s",
    "prefill_tokens_per_sec",
    "decode_tokens_per_sec",
    "peak_memory_mb",
    "cost_usd",
    "condition",
    "notes",
)


def eval_row(record):
    report = record.get("report") or summary(record)
    model = record["model_and_profile"]["models"][0]
    model_and_profile = record["model_and_profile"]
    seed = model_and_profile.get("seed")
    if seed is None:
        seed = dict(model_and_profile["applied"]).get("seed", "")
    return {
        "run_id": report["attempt_id"],
        "timestamp": report["start"]["utc"],
        "model_tag": model[0],
        "model_digest": model[1],
        "backend_type": record["local_only_proof"]["mode"],
        "backend_name": "playground-offline",
        "harness": "pascals-playground",
        "harness_version": "p4r-review-loop-v1" if record.get("review") else "p4-build-only-v1",
        "task_pack": "playground",
        "task": f"rung-{report['rung']}",
        "sampling_params": json.dumps(record["model_and_profile"]["applied"]),
        "seed": seed,
        "status": report["outcome"]["status"],
        "failure_reason": "" if report["outcome"]["status"] == "passed" else report["outcome"]["kind"],
        "wall_time_s": report["resources"]["elapsed_seconds"],
        "condition": condition(record),
        "notes": report["grade"],
    }


def condition(record):
    """Keep the builder and any review setup apart in exports."""
    builder = record["model_and_profile"]["models"][0]
    builder_identity = f"builder={builder[0]}@{builder[1]}"
    review = record.get("review")
    if not review:
        return f"playground-offline-unscored-export:{builder_identity}"
    mode = review.get("mode", {}).get("mode", "unrecorded")
    if mode in ("full", "calibration"):
        reviewer = "+".join(f"{tag}@{sha}" for tag, sha in review["reviewer_models"]) or "none"
        profile = review["reviewer_profile_hash"] or "none"
        role = "reviewer"
    else:
        identity = review.get("comparison_reviewer_models") or review["reviewer_models"]
        reviewer = "+".join(f"{tag}@{sha}" for tag, sha in identity) or "none"
        profile = review.get("comparison_reviewer_profile_hash") or review["reviewer_profile_hash"] or "none"
        role = "comparison_reviewer"
    arm = review.get("arm", "unrecorded")
    return (
        f"playground-offline-unscored-export:{builder_identity}:{mode}:"
        f"{role}={reviewer}:profile={profile}:arm={arm}"
    )


def export_evals(records, attempt_id):
    """Opt-in, idempotent CSV export under the private records root only.

    There is no output-path argument and no access to the original evals store.
    A symlink or hardlink destination is refused, including on a repeated call.
    """
    record = records.read(attempt_id)
    if record["outcome"] is None:
        raise ValueError("only terminal attempts can be exported")
    row = eval_row(record)
    path = records.root / "playground-evals.csv"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8", newline="") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("export must be a private, unlinked regular file")
        reader = csv.DictReader(stream)
        if info.st_size and reader.fieldnames != list(EVAL_COLUMNS):
            raise ValueError("unexpected Playground evals schema")
        rows = list(reader)
        if not any(item["run_id"] == attempt_id for item in rows):
            writer = csv.DictWriter(stream, fieldnames=EVAL_COLUMNS, lineterminator="\n")
            if not info.st_size:
                writer.writeheader()
            writer.writerow(row)
            stream.flush()
            os.fsync(stream.fileno())
    return path
