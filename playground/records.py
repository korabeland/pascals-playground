"""Private durable records, immutable closure, and independent crash recovery."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .contracts import Spec, digest
from .gates import EASTERN, Stop, night_key
from .reports import summary
from .scoring import cohort_key, cohort_key_for_spec, comparison_sample_key, task_identity


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, default=lambda x: x.isoformat())


NIGHT_ATTEMPTS = 3  # D12, 2026-11-05: "Approve, several nightly".
COMPARISON_REVIEWER_TAGS = {"qwen3.6:35b", "qwen3.8:27b-dflash2-nvfp4-64k"}
LIVE_MODES = (
    "staged-pascal-mock-only",
    "hermes-night-live",
    "ollama-calibration-night-live",
    "pilot-night-live",
)


def inputs_key(spec):
    """Work inputs without identity, approval or window: equal keys repeat work."""
    values = asdict(spec)
    for key in ("attempt_id", "parent_attempt", "approval", "admission_reference"):
        values.pop(key)
    for key in ("window_start", "window_end"):
        values.pop(key)
    if values["review"] is not None and values["review"]["repair_rounds"] is None:
        values["review"].pop("repair_rounds")  # Keeps pre-pilot keys unchanged.
    return digest(values)


def builder_request_key(spec):
    """What fixes a review attempt's first builder request: models, settings, brief, feedback.

    Paired arms on one task share it unless a recorded seed or other setting
    differs. Two such attempts in one night would send the same request twice.
    """
    review = spec.review
    if review is None or review.arm == "calibration":
        return None
    return digest([spec.models, spec.effective_settings, spec.brief, spec.previous_errors])


def comparison_arm_identity(review):
    """The arm and reviewer identity one comparison sample belongs to.

    Accepts a Review or a recorded review section. Pilot arms are named apart
    from the open-ended P4R arms, so the two samples never share a slot.
    """
    if review is None:
        return None
    data = review if isinstance(review, dict) else asdict(review)
    arm = data.get("arm")
    if arm not in ("full", "solo", "single"):
        return None
    if arm in ("solo", "single"):
        models = data.get("comparison_reviewer_models") or ()
        profile = data.get("comparison_reviewer_profile_hash")
    else:
        models = data.get("reviewer_models") or ()
        profile = data.get("reviewer_profile_hash")
    if data.get("repair_rounds") is not None:
        arm = "pilot-" + arm
    return arm, tuple(tuple(model) for model in models), profile


def recorded_seed(settings):
    return next((value for name, value in settings if name == "seed"), None)


def is_comparison_sample(arm, mode):
    """Solo baselines, full-process attempts and every diagnostician pilot arm."""
    return arm == "solo" or (arm == "full" and mode == "full") or mode == "pilot"


def _record_is_comparison_sample(record):
    review = record.get("review") or {}
    return is_comparison_sample(review.get("arm"), review.get("mode", {}).get("mode"))


def review_start(spec):
    review = spec.review
    return {
        "arm": review.arm,
        "reviewer_profile_hash": review.reviewer_profile_hash,
        "reviewer_models": review.reviewer_models,
        "comparison_reviewer_profile_hash": review.comparison_reviewer_profile_hash,
        "comparison_reviewer_models": review.comparison_reviewer_models,
        "repair_rounds": review.repair_rounds,
        "allowances": {
            "builder": {"limit": review.builder_requests, "used": 0},
            "reviewer": {"limit": review.reviewer_requests, "used": 0},
        },
        "shared_elapsed_limit_seconds": spec.limits.elapsed_seconds,
        "rounds": [],
        "calibration": None,
        "stop": None,
    }


def times(now):
    return {"utc": now.astimezone(timezone.utc).isoformat(), "eastern": now.astimezone(EASTERN).isoformat()}


class Records:
    def __init__(self, root: Path, repository: Path):
        self.root = Path(root).resolve()
        self.repository = Path(repository).resolve()
        if self.root.is_relative_to(self.repository):
            raise ValueError("private records must be outside the repository")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if stat.S_IMODE(self.root.stat().st_mode) & 0o077:
            raise ValueError("record directory must already be private to its owner")
        self.db = self.root / "attempts.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, start TEXT NOT NULL, terminal TEXT);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, event TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS reservations (
                    key TEXT PRIMARY KEY, id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS corrections (
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, correction TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS calibration_signoffs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, cohort_key TEXT NOT NULL, signoff TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS start_immutable BEFORE UPDATE OF start ON attempts
                    BEGIN SELECT RAISE(ABORT, 'start is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS closed_immutable BEFORE UPDATE ON attempts
                    WHEN OLD.terminal IS NOT NULL
                    BEGIN SELECT RAISE(ABORT, 'terminal record is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON attempts
                    BEGIN SELECT RAISE(ABORT, 'records are append only'); END;
                CREATE TRIGGER IF NOT EXISTS no_late_event BEFORE INSERT ON events
                    WHEN (SELECT terminal FROM attempts WHERE id=NEW.id) IS NOT NULL
                    BEGIN SELECT RAISE(ABORT, 'terminal record is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS event_immutable BEFORE UPDATE ON events
                    BEGIN SELECT RAISE(ABORT, 'events are append only'); END;
                CREATE TRIGGER IF NOT EXISTS event_no_delete BEFORE DELETE ON events
                    BEGIN SELECT RAISE(ABORT, 'events are append only'); END;
                CREATE TRIGGER IF NOT EXISTS correction_immutable BEFORE UPDATE ON corrections
                    BEGIN SELECT RAISE(ABORT, 'corrections are append only'); END;
                CREATE TRIGGER IF NOT EXISTS correction_no_delete BEFORE DELETE ON corrections
                    BEGIN SELECT RAISE(ABORT, 'corrections are append only'); END;
            """)
            db.executescript("""
                CREATE TRIGGER IF NOT EXISTS signoff_immutable BEFORE UPDATE ON calibration_signoffs
                    BEGIN SELECT RAISE(ABORT, 'calibration sign-offs are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS signoff_no_delete BEFORE DELETE ON calibration_signoffs
                    BEGIN SELECT RAISE(ABORT, 'calibration sign-offs are append only'); END;
            """)
        os.chmod(self.db, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=5)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def claim(self, attempt_id):
        path = self.root / (digest(attempt_id) + ".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("attempt still has a supervisor") from None
            yield fd
        finally:
            os.close(fd)

    def start(self, spec: Spec, now):
        record = {
            "schema": 1,
            "identity": {
                "attempt_id": spec.attempt_id,
                "parent_attempt": spec.parent_attempt,
                "mode": spec.mode,
                "rung": spec.rung,
                "theme": spec.theme,
                # Solo baselines and reviewer calibration are comparisons, not
                # scored attempts; they never spend a rung failure.
                "scored": spec.rung > 0 and (spec.review is None or spec.review.arm == "full"),
            },
            "approval": {
                "day": asdict(spec.approval) if spec.approval else None,
                "nightshift": spec.admission_reference,
                "binding": spec.binding(),
            },
            "model_and_profile": {
                "profile": spec.profile,
                "configuration_hash": spec.profile_hash,
                "models": spec.models,
                "applied": spec.effective_settings,
                "seed": recorded_seed(spec.effective_settings),
                "unsupported": spec.unsupported_settings,
                "limits": asdict(spec.limits),
            },
            "local_only_proof": {
                "mode": "not-yet-admitted",
                "resolved_models": spec.models,
                "network_log": [],
                "tool_policies": [],
                "research_fetches": [],
                "page_checker": "not yet run",
            },
            "time": {"start": times(now), "end": None, "interruption": None},
            "resources": {
                "headroom_gib": {"reserve": 4, "browser_tools": 4, "model_growth": 6, "total": 14},
                "own_process_limit_gib": 10,
                "builder_peak_gib": None,
                "limits": asdict(spec.limits),
                "trace": [],
                "peak_own_gib": 0,
                "peak_tool_gib": 0,
                "requests": 0,
                "tool_calls": 0,
                "elapsed_seconds": 0,
            },
            "brief_and_inputs": {
                "brief": spec.brief,
                "brief_hash": digest(spec.brief),
                "task_identity": task_identity(spec.brief, spec.parent_bundle_hash),
                "parent_bundle_hash": spec.parent_bundle_hash,
                "shelf_manifest": spec.shelf_manifest,
                "skill_hashes": spec.skill_hashes,
                "previous_errors": spec.previous_errors,
                "inputs_key": inputs_key(spec),
                "builder_request_key": builder_request_key(spec),
            },
            "checker": {"version": None, "setup": "not_run", "checks": {}, "verdict": "not_run"},
            "review": None if spec.review is None else review_start(spec),
            "outcome": None,
            "written_grade": None,
            "log": [],
        }
        with self.connect() as db:
            db.execute("INSERT INTO attempts(id,start) VALUES (?,?)", (spec.attempt_id, encode(record)))

    def reserve(self, spec, now, checker_version=None, *, transport_mode=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._has_unreleased_staged_request(db, spec.attempt_id):
                raise Stop("upstream_release_unproven", "setup_failure")
            terminal_records = [
                json.loads(value)
                for (value,) in db.execute("SELECT terminal FROM attempts WHERE terminal IS NOT NULL")
            ]
            failures = 0
            actual_review_mode = self.review_mode(spec, terminal_records, checker_version)
            if spec.mode == "night":
                self._reserve_night(db, spec, now, actual_review_mode, transport_mode=transport_mode)
            comparison_counts = {}
            full_cohort = cohort_key_for_spec(spec, checker_version, "full", arm="full")
            solo_cohort = cohort_key_for_spec(spec, checker_version, "solo", arm="solo")
            sample_base = comparison_sample_key(full_cohort)
            reviewer_identity = (solo_cohort["reviewer_models"], solo_cohort["reviewer_profile"])
            for record in terminal_records:
                if record["outcome"]["status"] not in ("passed", "failed"):
                    continue
                key = cohort_key(record)
                sample_key = comparison_sample_key(key)
                identity = (key["reviewer_models"], key["reviewer_profile"])
                if key["arm"] == "full" and key["review_mode"] == "full":
                    arm = "full"
                elif key["arm"] == "solo" and key["review_mode"] == "solo":
                    arm = "solo"
                else:
                    continue
                comparison_counts[(sample_key, identity, arm)] = (
                    comparison_counts.get((sample_key, identity, arm), 0) + 1
                )

            def sample_complete(sample_key, identity):
                return (
                    {model[0] for model in identity[0]}.issubset(COMPARISON_REVIEWER_TAGS)
                    and comparison_counts.get((sample_key, identity, "full"), 0) >= 10
                    and comparison_counts.get((sample_key, identity, "solo"), 0) >= 10
                )

            comparison_complete = sample_complete(sample_base, reviewer_identity)
            comparison_sample = spec.review is not None and is_comparison_sample(
                spec.review.arm, actual_review_mode
            )
            failed_retries = []
            for record in terminal_records:
                if record["outcome"]["kind"] == "upstream_release_unproven" and not self._has_release_receipt(
                    record["log"]
                ):
                    raise Stop("upstream_release_unproven", "setup_failure")
                record_key = cohort_key(record)
                comparison_arm = _record_is_comparison_sample(record)
                if (
                    record["identity"]["rung"] == spec.rung
                    and record["outcome"]["counts_as_failure"]
                    and (
                        not comparison_arm
                        or sample_complete(
                            comparison_sample_key(record_key),
                            (record_key["reviewer_models"], record_key["reviewer_profile"]),
                        )
                    )
                ):
                    failures += 1
                if (
                    spec.mode == "night"
                    and not comparison_sample
                    and record["identity"]["rung"] == spec.rung
                    and record["outcome"]["status"] == "failed"
                    and not _record_is_comparison_sample(record)
                ):
                    failed_retries.append(record)
            if failed_retries:
                previous = max(failed_retries, key=lambda item: item["time"]["end"]["utc"])
                previous_errors = previous["brief_and_inputs"].get("previous_errors", [])
                if not spec.previous_errors or list(spec.previous_errors) == previous_errors:
                    raise Stop("retry_correction_required", "setup_failure")
            if spec.rung > 0 and failures >= 3 and (comparison_complete or not comparison_sample):
                raise Stop("rung_paused", "setup_failure")
            if spec.mode == "day":
                keys = ["approval:" + spec.approval.reference]
                try:
                    db.execute("INSERT INTO reservations VALUES (?,?)", (keys[0], spec.attempt_id))
                except sqlite3.IntegrityError:
                    raise Stop("approval_used", "setup_failure") from None
            if spec.review is not None:
                db.execute(
                    "INSERT INTO events(id,event) VALUES (?,?)",
                    (
                        spec.attempt_id,
                        encode({"kind": "review_mode", "data": {"mode": actual_review_mode}}),
                    ),
                )
        return actual_review_mode

    def _reserve_night(self, db, spec, now, actual_review_mode=None, *, transport_mode=None):
        """Up to NIGHT_ATTEMPTS sequential attempts per Eastern night (D12).

        Attempts never overlap: another attempt whose supervisor still holds
        its lock refuses this one. Each slot is consumed by any started
        attempt, including crashes. Identical work inputs cannot repeat
        within a night (R19); arms and recorded seeds are part of those inputs.
        Review arms that would open with the same builder request are refused
        here too, as a setup failure, instead of failing mid-attempt.

        Live builder time is one P5 attempt a night, or one diagnostician
        pilot task a night: its three arms, one attempt each, never mixed with
        a P5 attempt or with another pilot task.
        """
        night = night_key(now)
        rows = db.execute(
            "SELECT key,id FROM reservations WHERE key LIKE ?", ("night:" + night + "%",)
        ).fetchall()
        task = task_identity(spec.brief, spec.parent_bundle_hash)
        prior_modes = {}
        for _, attempt_id in rows:
            for (value,) in db.execute("SELECT event FROM events WHERE id=?", (attempt_id,)):
                event = json.loads(value)
                if event.get("kind") == "network_policy" and event.get("data", {}).get("mode"):
                    prior_modes[attempt_id] = event["data"]["mode"]
        prior_p5 = "hermes-night-live" in prior_modes.values()
        prior_pilot_tasks = set()
        for attempt_id, prior_mode in prior_modes.items():
            if prior_mode == "pilot-night-live":
                (start,) = db.execute("SELECT start FROM attempts WHERE id=?", (attempt_id,)).fetchone()
                prior_pilot_tasks.add(json.loads(start)["brief_and_inputs"].get("task_identity"))
        if transport_mode == "hermes-night-live" and (prior_p5 or prior_pilot_tasks):
            raise Stop("night_used", "setup_failure")
        if transport_mode == "pilot-night-live" and (prior_p5 or prior_pilot_tasks - {task}):
            raise Stop("night_used", "setup_failure")
        if len(rows) >= NIGHT_ATTEMPTS:
            raise Stop("night_used", "setup_failure")
        used = {attempt for _, attempt in rows}
        others = [
            attempt_id
            for attempt_id, terminal in db.execute(
                "SELECT id,terminal FROM attempts WHERE id<>?", (spec.attempt_id,)
            )
            if terminal is None
        ]
        if any(self._supervised(attempt_id) for attempt_id in others):
            raise Stop("attempt_active", "setup_failure")
        repeat, opening = inputs_key(spec), builder_request_key(spec)
        comparison_sample = spec.review is not None and is_comparison_sample(
            spec.review.arm, actual_review_mode
        )
        arm_identity = comparison_arm_identity(spec.review) if comparison_sample else None
        seed = recorded_seed(spec.effective_settings)
        if comparison_sample and (seed is None or seed == ""):
            raise Stop("comparison_seed_required", "setup_failure")
        for attempt_id in used:
            start, terminal = db.execute(
                "SELECT start,terminal FROM attempts WHERE id=?", (attempt_id,)
            ).fetchone()
            earlier_record = json.loads(terminal or start)
            if terminal is None and earlier_record.get("review"):
                for (value,) in db.execute("SELECT event FROM events WHERE id=? ORDER BY seq", (attempt_id,)):
                    event = json.loads(value)
                    if event["kind"] == "review_mode":
                        earlier_record["review"]["mode"] = event["data"]
            earlier = earlier_record["brief_and_inputs"]
            earlier_review = earlier_record.get("review") or {}
            earlier_is_comparison = _record_is_comparison_sample(earlier_record)
            earlier_arm_identity = comparison_arm_identity(earlier_review or None)
            if (
                arm_identity is not None
                and earlier_arm_identity == arm_identity
                and earlier.get("task_identity") == task
            ):
                raise Stop("comparison_attempt_used", "setup_failure")
            earlier_seed = recorded_seed(earlier_record["model_and_profile"].get("applied", ()))
            if (
                arm_identity is not None
                and earlier_is_comparison
                and earlier.get("task_identity") == task
                and earlier_seed == seed
            ):
                raise Stop("comparison_seed_reused", "setup_failure")
            if earlier.get("inputs_key") == repeat or (
                opening is not None and earlier.get("builder_request_key") == opening
            ):
                raise Stop("night_repeat", "setup_failure")
        for slot in range(1, NIGHT_ATTEMPTS + 1):
            try:
                db.execute(
                    "INSERT INTO reservations VALUES (?,?)", (f"night:{night}:{slot}", spec.attempt_id)
                )
                return slot
            except sqlite3.IntegrityError:
                continue
        raise Stop("night_used", "setup_failure")

    def _supervised(self, attempt_id):
        path = self.root / (digest(attempt_id) + ".lock")
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    def reserve_request(self, spec, now, prompt, role="builder"):
        # Night fingerprint persists across crashes and unscored practice attempts.
        # It hashes the effective request: role, resolved model and applied
        # settings (such as a recorded seed) plus the exact prompt.
        scope = night_key(now) if spec.mode == "night" else spec.attempt_id
        models = spec.models
        if role == "reviewer":
            models = (spec.review.reviewer_profile_hash, spec.review.reviewer_models)
        key = "request:" + digest([scope, role, models, spec.effective_settings, prompt])
        legacy_key = "request:" + digest([scope, prompt])
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._has_unreleased_staged_request(db, spec.attempt_id):
                raise Stop("upstream_release_unproven", "setup_failure")
            if db.execute("SELECT 1 FROM reservations WHERE key=?", (legacy_key,)).fetchone():
                raise Stop("duplicate_request")
            try:
                db.execute("INSERT INTO reservations VALUES (?,?)", (key, spec.attempt_id))
            except sqlite3.IntegrityError:
                raise Stop("duplicate_request") from None

    @staticmethod
    def _has_release_receipt(events):
        return any(
            event["kind"] == "transport_cleanup"
            and event["data"].get("local_complete") is True
            and event["data"].get("upstream_released") is True
            for event in events
        )

    @staticmethod
    def _has_unreleased_staged_request(db, excluding_attempt):
        attempts = db.execute("SELECT id,terminal FROM attempts WHERE id<>?", (excluding_attempt,))
        for attempt_id, terminal in attempts:
            events = [
                json.loads(value)
                for (value,) in db.execute("SELECT event FROM events WHERE id=? ORDER BY seq", (attempt_id,))
            ]
            staged = any(
                event["kind"] == "network_policy" and event["data"].get("mode") in LIVE_MODES
                for event in events
            )
            requested = any(event["kind"] == "request" for event in events)
            released = Records._has_release_receipt(events)
            if staged and requested and not released:
                return True
            if terminal is not None:
                record = json.loads(terminal)
                if record["outcome"]["kind"] == "upstream_release_unproven" and not released:
                    return True
        return False

    def event(self, attempt_id, kind, data, now=None, elapsed=None):
        event = {"kind": kind, "data": data}
        if now is not None:
            event["time"] = times(now)
            event["elapsed_seconds"] = elapsed
        with self.connect() as db:
            if kind == "request":
                db.execute("BEGIN IMMEDIATE")
                if self._has_unreleased_staged_request(db, attempt_id):
                    raise Stop("upstream_release_unproven", "setup_failure")
            db.execute(
                "INSERT INTO events(id,event) VALUES (?,?)",
                (attempt_id, encode(event)),
            )

    def read(self, attempt_id):
        with self.connect() as db:
            row = db.execute("SELECT start,terminal FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            record = json.loads(row[1] or row[0])
            if row[1] is not None:
                return record
            events = [
                json.loads(e)
                for (e,) in db.execute("SELECT event FROM events WHERE id=? ORDER BY seq", (attempt_id,))
            ]
        for event in events:
            kind, data = event["kind"], event["data"]
            record["log"].append(event)
            if "time" in event:
                record["time"]["last_observed"] = event["time"]
                record["resources"]["elapsed_seconds"] = event["elapsed_seconds"]
            if kind == "memory":
                resources = record["resources"]
                resources["trace"].append(data)
                for key in ("own_gib", "tool_gib"):
                    resources["peak_" + key] = max(resources["peak_" + key], data[key])
            elif kind in ("request", "tool"):
                record["resources"]["requests" if kind == "request" else "tool_calls"] += 1
                if kind == "request" and record.get("review") and data.get("role"):
                    record["review"]["allowances"][data["role"]]["used"] += 1
            elif kind == "review_round" and record.get("review"):
                record["review"]["rounds"].append(data)
            elif kind == "review_note" and record.get("review") and record["review"]["rounds"]:
                record["review"]["rounds"][-1]["reviewer"] = data
            elif kind == "review_swap" and record.get("review") and record["review"]["rounds"]:
                record["review"]["rounds"][-1]["swap"] = data
            elif kind == "review_calibration" and record.get("review"):
                record["review"]["calibration"] = data
            elif kind == "review_mode" and record.get("review"):
                record["review"]["mode"] = data
            elif kind == "review_stop" and record.get("review"):
                record["review"]["stop"] = data
            elif kind == "checker":
                record["checker"] = data
                if data.get("version") == "p3-deterministic-v1":
                    record["local_only_proof"]["page_checker"] = data.get("private_round")
            elif kind == "elapsed":
                record["resources"]["elapsed_seconds"] = data
            elif kind == "network_policy":
                if "mode" in data:
                    record["local_only_proof"]["mode"] = data["mode"]
                if data.get("mode") in ("hermes-night-live", "pilot-night-live"):
                    record["resources"]["builder_peak_gib"] = data["builder_peak_gib"]
                record["local_only_proof"]["network_log"].append(data)
            elif kind == "tool_started":
                record["local_only_proof"]["tool_policies"].append(data)
            elif kind == "supervisor_backstop":
                record["resources"]["supervisor_elapsed_seconds"] = data["seconds"]
        return record

    def finish(self, attempt_id, now, outcome, reason):
        record = self.read(attempt_id)
        if record["outcome"] is not None:
            return record  # Idempotent finalizer, never revises a prior result.
        # A forked fake clock does not advance the supervisor's copy. Preserve
        # the child's last durable observation when recovering a crash.
        observed = record["time"].get("last_observed", record["time"]["start"])
        now = max(now, datetime.fromisoformat(observed["utc"]))
        record["time"]["end"] = times(now)
        if outcome != "passed":
            record["time"]["interruption"] = reason
        record["outcome"] = {
            "status": outcome,
            "kind": reason,
            "resource_abort": reason
            in {
                "elapsed_limit",
                "request_timeout",
                "request_limit",
                "builder_request_limit",
                "reviewer_request_limit",
                "tool_timeout",
                "tool_limit",
                "reply_limit",
                "cut_off",
                "memory_pressure",
                "memory_headroom",
                "swap_growth",
                "own_memory_limit",
                "tool_memory_limit",
            },
            "counts_as_failure": outcome == "failed" and record["identity"]["scored"],
        }
        calibration = (record.get("review") or {}).get("calibration")
        if calibration:
            result = "passed" if calibration["passed"] else "missed"
            record["written_grade"] = (
                f"reviewer calibration automatic score: caught {calibration['caught']} of {calibration['of']}; "
                f"automatic screen threshold {calibration['bar']}, {result}. "
                "This is not a trust decision. Browser checks were not run."
            )
        elif outcome == "passed":
            claim = (
                "The deterministic browser checks passed; see the private checker round."
                if record["checker"]["version"] == "p3-deterministic-v1"
                else "The deterministic P1 service checks passed; no page was built or judged."
            )
            record["written_grade"] = f"{outcome}: {reason}. {claim}"
        else:
            record["written_grade"] = (
                f"{outcome}: {reason}. The run stopped at {reason}; inspect the recorded inputs and trace before retrying."
            )
        record["report"] = summary(record)
        with self.connect() as db:
            db.execute(
                "UPDATE attempts SET terminal=? WHERE id=? AND terminal IS NULL", (encode(record), attempt_id)
            )
        return self.read(attempt_id)

    def terminal(self):
        """Every closed record, oldest first, for scoring and reports."""
        with self.connect() as db:
            rows = db.execute("SELECT terminal FROM attempts WHERE terminal IS NOT NULL ORDER BY rowid")
            return [json.loads(value) for (value,) in rows]

    def calibration_signoffs(self):
        with self.connect() as db:
            return [
                json.loads(value)
                for (value,) in db.execute("SELECT signoff FROM calibration_signoffs ORDER BY rowid")
            ]

    def sign_off_calibration(self, cohort, confirmed_catches, *, signed_by="lab", signed_at=None):
        """Record the lab's durable calibration decision for a full comparison cohort."""
        from .review import CALIBRATION_FIXTURES

        required = {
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
        }
        if set(cohort) != required or cohort["arm"] != "full" or cohort["review_mode"] != "full":
            raise ValueError("sign-off requires a complete full-process comparison cohort")
        if (
            not isinstance(confirmed_catches, int)
            or isinstance(confirmed_catches, bool)
            or not 0 <= confirmed_catches <= 6
        ):
            raise ValueError("confirmed catches must be between zero and six")
        if signed_by != "lab":
            raise ValueError("calibration sign-off must be recorded by lab")
        signed_at = signed_at or datetime.now(timezone.utc)
        if isinstance(signed_at, datetime):
            timestamp = signed_at
        else:
            timestamp = datetime.fromisoformat(signed_at)
        if timestamp.utcoffset() is None:
            raise ValueError("sign-off time must include a timezone")
        signed_at = timestamp.astimezone(timezone.utc).isoformat()
        cohort = dict(cohort)
        signoff = {
            "cohort": cohort,
            "reviewer_models": cohort["reviewer_models"],
            "reviewer_profile": cohort["reviewer_profile"],
            "fixtures": sorted(CALIBRATION_FIXTURES),
            "confirmed_catches": confirmed_catches,
            "signed_by": signed_by,
            "signed_at": signed_at,
        }
        with self.connect() as db:
            db.execute(
                "INSERT INTO calibration_signoffs(cohort_key,signoff) VALUES (?,?)",
                (digest(cohort), encode(signoff)),
            )
        return signoff

    def reviewer_calibrated(self, spec, checker_version):
        """Only a cohort-specific lab sign-off enables screenshot trust."""
        review = spec.review
        if review is None or review.arm not in ("full", "calibration"):
            return False
        cohort = cohort_key_for_spec(spec, checker_version, "full", arm="full")
        key = digest(cohort)
        latest = next(
            (row for row in reversed(self.calibration_signoffs()) if digest(row["cohort"]) == key),
            None,
        )
        return bool(latest and latest["signed_by"] == "lab" and latest["confirmed_catches"] >= 5)

    def review_mode(self, spec, records=None, checker_version=None):
        review = spec.review
        if review is not None and review.repair_rounds is not None:
            # The diagnostician pilot: unscored, its own cohorts, no fallback.
            return "pilot"
        if review is None or review.arm != "full":
            return review.arm if review else "fixed"
        from .scoring import score

        expected = {
            "rung": spec.rung,
            "arm": "full",
            "builder_models": tuple(tuple(model) for model in spec.models),
            "builder_profile": spec.profile_hash,
            "reviewer_models": tuple(tuple(model) for model in review.reviewer_models),
            "reviewer_profile": review.reviewer_profile_hash,
            "review_mode": "full",
            "task_identity": task_identity(spec.brief, spec.parent_bundle_hash),
            "checker": checker_version,
            "skills": digest(spec.skill_hashes),
            "tools": digest(["read", "write"]),
        }
        missed_bar = any(
            row["cohort"] == expected and row["status"] == "missed"
            for row in score(self.terminal() if records is None else records, self.calibration_signoffs())[
                "reviewer_models"
            ]
        )
        return (
            "solo_fallback" if not self.reviewer_calibrated(spec, checker_version) or missed_bar else "full"
        )

    def correct(self, attempt_id, correction):
        self.read(attempt_id)
        with self.connect() as db:
            db.execute(
                "INSERT INTO corrections(id,correction) VALUES (?,?)", (attempt_id, encode(correction))
            )

    def recover(self, now):
        """Independent finalizer. An OS lock, not a reused PID, proves abandonment."""
        with self.connect() as db:
            ids = [i for (i,) in db.execute("SELECT id FROM attempts WHERE terminal IS NULL")]
        recovered = []
        for attempt_id in ids:
            try:
                with self.claim(attempt_id):
                    record = self.read(attempt_id)
                    staged = record["local_only_proof"]["mode"] in LIVE_MODES
                    unproven = (
                        staged
                        and record["resources"]["requests"] > 0
                        and not self._has_release_receipt(record["log"])
                    )
                    reason = "upstream_release_unproven" if unproven else "incomplete_run"
                    recovered.append(self.finish(attempt_id, now, "failed", reason))
            except RuntimeError:
                continue
        return recovered
