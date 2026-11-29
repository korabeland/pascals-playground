"""P4R scoring. Full-process, solo and each reviewer model stay in separate cohorts.

The success bar is fixed before runs: the reviewer catches at least 5 of 6
broken fixtures; the full process passes at least 15 percentage points more
often than solo over at least 10 decided attempts per rung in each arm; and
reviewer suggestions break previously passing checks in no more than 1 round
in 10. The same bar applies to each reviewer model. If it is missed, the
fallback is the solo loop: checker failures straight to the builder.
"""

from __future__ import annotations

from .contracts import digest

UPLIFT_POINTS = 15
MIN_ATTEMPTS = 10
MAX_BREAK_RATE = 0.1
FALLBACK = "solo loop: checker failures straight to the builder, fully local"
TOOL_SET = digest(["read", "write"])


def _models(value):
    return tuple(tuple(m) for m in value or ())


def task_identity(brief, parent_bundle_hash):
    return digest({"brief": brief, "parent_bundle_hash": parent_bundle_hash})


def _cohort_key(
    *,
    rung,
    arm,
    builder_models,
    builder_profile,
    reviewer_models,
    reviewer_profile,
    review_mode,
    task_identity,
    checker,
    skills,
):
    return {
        "rung": rung,
        "arm": arm,
        "builder_models": _models(builder_models),
        "builder_profile": builder_profile,
        "reviewer_models": _models(reviewer_models),
        "reviewer_profile": reviewer_profile,
        "review_mode": review_mode,
        "task_identity": task_identity,
        "checker": checker,
        "skills": skills,
        "tools": TOOL_SET,
    }


def cohort_key(record):
    review = record.get("review") or {}
    return _cohort_key(
        rung=record["identity"]["rung"],
        arm=review.get("arm", "fixed"),
        builder_models=record["model_and_profile"]["models"],
        builder_profile=record["model_and_profile"]["configuration_hash"],
        reviewer_models=review.get("reviewer_models") or review.get("comparison_reviewer_models"),
        reviewer_profile=review.get("reviewer_profile_hash")
        or review.get("comparison_reviewer_profile_hash"),
        review_mode=review.get("mode", {}).get("mode", "unrecorded"),
        task_identity=record["brief_and_inputs"].get("task_identity"),
        checker=record["checker"].get("version"),
        skills=digest(record["brief_and_inputs"].get("skill_hashes", [])),
    )


def cohort_key_for_spec(spec, checker, review_mode, arm=None):
    review = spec.review
    arm = arm or (review.arm if review else "fixed")
    if review is None:
        reviewer_models, reviewer_profile = (), None
    elif review.arm in ("solo", "single"):
        reviewer_models = review.comparison_reviewer_models
        reviewer_profile = review.comparison_reviewer_profile_hash
    else:
        reviewer_models = review.reviewer_models
        reviewer_profile = review.reviewer_profile_hash
    if arm not in ("full", "solo", "single"):
        reviewer_models, reviewer_profile = (), None
    return _cohort_key(
        rung=spec.rung,
        arm=arm,
        builder_models=spec.models,
        builder_profile=spec.profile_hash,
        reviewer_models=reviewer_models,
        reviewer_profile=reviewer_profile,
        review_mode=review_mode,
        task_identity=task_identity(spec.brief, spec.parent_bundle_hash),
        checker=checker,
        skills=digest(spec.skill_hashes),
    )


def comparison_sample_key(key):
    return tuple(
        (field, key[field])
        for field in (
            "rung",
            "builder_models",
            "builder_profile",
            "task_identity",
            "checker",
            "skills",
            "tools",
        )
    )


def _baseline_key(key):
    return {
        k: key[k]
        for k in (
            "rung",
            "builder_models",
            "builder_profile",
            "checker",
            "skills",
            "tools",
            "task_identity",
            "reviewer_models",
            "reviewer_profile",
        )
    }


def _cohort(key, records):
    statuses = [r["outcome"]["status"] for r in records]
    passed, failed = statuses.count("passed"), statuses.count("failed")
    rounds = [rnd for r in records for rnd in (r.get("review") or {}).get("rounds", [])]
    coached = [rnd for rnd in rounds if rnd.get("after_reviewer_note")]
    breaks = [rnd for rnd in coached if rnd.get("broke")]
    kinds = {}
    for record in records:
        kinds[record["outcome"]["kind"]] = kinds.get(record["outcome"]["kind"], 0) + 1
    return {
        **key,
        "attempts": len(records),
        "decided": passed + failed,
        "passed": passed,
        "pass_rate": passed / (passed + failed) if passed + failed else None,
        # Aborts and setup failures are excluded from the rate, never hidden.
        "operational_aborts": statuses.count("operational_abort"),
        "setup_failures": statuses.count("setup_failure"),
        "outcomes": kinds,
        "rounds": len(rounds),
        "coached_rounds": len(coached),
        "breaking_rounds": len(breaks),
        "attempt_ids": [r["identity"]["attempt_id"] for r in records],
    }


def _calibrations(records):
    latest = {}
    for record in records:
        data = (record.get("review") or {}).get("calibration")
        if data:
            latest[(data["reviewer_profile_hash"], _models(data["reviewer_models"]))] = {
                "attempt_id": record["identity"]["attempt_id"],
                "caught": data["caught"],
                "of": data["of"],
                "automatic_passed": data["passed"],
            }
    return latest


PILOT_ARMS = ("single", "solo", "full")
SWAP_FIELDS = ("builder_unload_seconds", "reviewer_unload_seconds", "builder_reload_seconds")


def _pilot_arm(records):
    """First-repair pass rate and its companions for one pilot arm.

    A repair attempt is a decided attempt whose first draft reached the
    checker and failed it. First drafts that pass count separately and are
    never repair attempts. Aborts and setup failures stay out of every rate.
    """
    decided = [r for r in records if r["outcome"]["status"] in ("passed", "failed")]
    first_draft_passes = repair_attempts = first_repair_passes = unchecked = 0
    broken_rounds = broken_checks = 0
    swap_seconds = 0.0
    for record in records:
        for entry in (record.get("review") or {}).get("rounds", []):
            swap = entry.get("swap") or {}
            swap_seconds += sum(swap.get(name) or 0 for name in SWAP_FIELDS)
        for event in record.get("log", []):
            if event.get("kind") == "reviewer_residency":
                timing = event.get("data", {})
                swap_seconds += timing.get("reviewer_unload_seconds", timing.get("seconds", 0)) or 0
    for record in decided:
        rounds = (record.get("review") or {}).get("rounds", [])
        if not rounds:
            unchecked += 1
            continue
        if not rounds[0]["failed"]:
            first_draft_passes += 1
            continue
        repair_attempts += 1
        if len(rounds) > 1:
            if not rounds[1]["failed"] and record["outcome"]["status"] == "passed":
                first_repair_passes += 1
            if rounds[1].get("broke"):
                broken_rounds += 1
                broken_checks += len(rounds[1]["broke"])
    passed = sum(r["outcome"]["status"] == "passed" for r in decided)
    seconds = sum(r["resources"].get("elapsed_seconds") or 0 for r in decided)
    statuses = [r["outcome"]["status"] for r in records]
    return {
        "attempts": len(records),
        "decided": len(decided),
        "operational_aborts": statuses.count("operational_abort"),
        "setup_failures": statuses.count("setup_failure"),
        "tasks": len({r["brief_and_inputs"].get("task_identity") for r in records}),
        "first_draft_passes": first_draft_passes,
        "first_draft_unchecked": unchecked,
        "repair_attempts": repair_attempts,
        "first_repair_passes": first_repair_passes,
        "first_repair_pass_rate": first_repair_passes / repair_attempts if repair_attempts else None,
        "final_passes": passed,
        "final_pass_rate": passed / len(decided) if decided else None,
        "repair_rounds_with_new_breaks": broken_rounds,
        "newly_broken_checks": broken_checks,
        "decided_seconds": seconds,
        "seconds_per_pass": seconds / passed if passed else None,
        "swap_seconds": swap_seconds,
        "attempt_ids": [r["identity"]["attempt_id"] for r in records],
    }


def pilot(records):
    """The diagnostician pilot: three arms per builder, reviewer and checker, across tasks."""
    groups = {}
    for record in records:
        review = record.get("review") or {}
        if review.get("mode", {}).get("mode") != "pilot" or review.get("arm") not in PILOT_ARMS:
            continue
        key = {
            name: value
            for name, value in cohort_key(record).items()
            if name not in ("arm", "task_identity", "review_mode")
        }
        group = groups.setdefault(digest(key), (key, {arm: [] for arm in PILOT_ARMS}))
        group[1][review["arm"]].append(record)
    return [
        {
            **key,
            "measure": "first_repair_pass_rate",
            "arms": {arm: _pilot_arm(items) for arm, items in arms.items()},
        }
        for key, arms in groups.values()
    ]


def score(records, calibration_signoffs=()):
    """Group terminal records into cohorts and judge the bar per reviewer model."""
    terminal = [r for r in records if r.get("outcome")]
    groups = {}
    for record in terminal:
        if (record.get("review") or {}).get("arm") == "calibration":
            continue
        key = cohort_key(record)
        groups.setdefault(digest(key), (key, []))[1].append(record)
    cohorts = [_cohort(key, items) for key, items in groups.values()]
    calibrations = _calibrations(terminal)
    signoffs = {digest(row["cohort"]): row for row in calibration_signoffs}
    bar = []
    for full in (c for c in cohorts if c["arm"] == "full" and c["review_mode"] == "full"):
        solo = next(
            (
                c
                for c in cohorts
                if c["arm"] == "solo"
                and c["review_mode"] == "solo"
                and _baseline_key(c) == _baseline_key(full)
            ),
            None,
        )
        automatic_calibration = calibrations.get((full["reviewer_profile"], full["reviewer_models"]))
        signoff = signoffs.get(
            digest(
                {
                    key: full[key]
                    for key in (
                        "rung",
                        "arm",
                        "builder_models",
                        "builder_profile",
                        "reviewer_models",
                        "reviewer_profile",
                        "review_mode",
                        "task_identity",
                        "checker",
                        "skills",
                        "tools",
                    )
                }
            )
        )
        enough = bool(solo and full["decided"] >= MIN_ATTEMPTS and solo["decided"] >= MIN_ATTEMPTS)
        uplift = (full["pass_rate"] - solo["pass_rate"]) * 100 if enough else None
        uplift_met = (
            100 * (full["passed"] * solo["decided"] - solo["passed"] * full["decided"])
            >= UPLIFT_POINTS * full["decided"] * solo["decided"]
            if enough
            else None
        )
        break_rate = full["breaking_rounds"] / full["coached_rounds"] if full["coached_rounds"] else None
        checks = {
            "calibration": None if signoff is None else signoff["confirmed_catches"] >= 5,
            "uplift": uplift_met,
            "breaks": None if full["coached_rounds"] < MIN_ATTEMPTS else break_rate <= MAX_BREAK_RATE,
        }
        if False in checks.values():
            status = "missed"
        elif None in checks.values():
            status = "insufficient_data"
        else:
            status = "met"
        bar.append(
            {
                "cohort": {
                    key: full[key]
                    for key in (
                        "rung",
                        "arm",
                        "builder_models",
                        "builder_profile",
                        "reviewer_models",
                        "reviewer_profile",
                        "review_mode",
                        "task_identity",
                        "checker",
                        "skills",
                        "tools",
                    )
                },
                "rung": full["rung"],
                "reviewer_models": full["reviewer_models"],
                "reviewer_profile": full["reviewer_profile"],
                "builder_models": full["builder_models"],
                "calibration": signoff,
                "automatic_calibration": automatic_calibration,
                "full": {"decided": full["decided"], "pass_rate": full["pass_rate"]},
                "solo": None
                if solo is None
                else {"decided": solo["decided"], "pass_rate": solo["pass_rate"]},
                "uplift_points": uplift,
                "break_rate": break_rate,
                "checks": checks,
                "status": status,
                "fallback": FALLBACK if status == "missed" else None,
            }
        )
    return {
        "schema": 1,
        "bar": {
            "calibration_caught": "5 of 6",
            "uplift_points": UPLIFT_POINTS,
            "min_decided_attempts": MIN_ATTEMPTS,
            "max_break_rate": MAX_BREAK_RATE,
        },
        "cohorts": cohorts,
        "calibrations": [
            {
                "reviewer_profile": k[0],
                "reviewer_models": k[1],
                "label": "automatic_word_match_not_a_trust_decision",
                **v,
            }
            for k, v in calibrations.items()
        ],
        "reviewer_models": bar,
        "pilot": pilot(terminal),
    }
