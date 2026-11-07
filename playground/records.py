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


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, default=lambda x: x.isoformat())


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
                "scored": spec.rung > 0,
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
                "envelope_gib": {"reserve": 4, "browser_tools": 4, "model_growth": 6},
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
                "parent_bundle_hash": spec.parent_bundle_hash,
                "shelf_manifest": spec.shelf_manifest,
                "skill_hashes": spec.skill_hashes,
                "previous_errors": spec.previous_errors,
            },
            "checker": {"version": None, "setup": "not_run", "checks": {}, "verdict": "not_run"},
            "outcome": None,
            "written_grade": None,
            "log": [],
        }
        with self.connect() as db:
            db.execute("INSERT INTO attempts(id,start) VALUES (?,?)", (spec.attempt_id, encode(record)))

    def reserve(self, spec, now):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._has_unreleased_staged_request(db, spec.attempt_id):
                raise Stop("upstream_release_unproven", "setup_failure")
            if spec.mode == "night":
                try:
                    db.execute(
                        "INSERT INTO reservations VALUES (?,?)",
                        ("night:" + night_key(now), spec.attempt_id),
                    )
                except sqlite3.IntegrityError:
                    raise Stop("night_used", "setup_failure") from None
            failures = 0
            failed_retries = []
            for (value,) in db.execute("SELECT terminal FROM attempts WHERE terminal IS NOT NULL"):
                record = json.loads(value)
                if record["outcome"]["kind"] == "upstream_release_unproven" and not self._has_release_receipt(
                    record["log"]
                ):
                    raise Stop("upstream_release_unproven", "setup_failure")
                if record["identity"]["rung"] == spec.rung and record["outcome"]["counts_as_failure"]:
                    failures += 1
                if (
                    spec.mode == "night"
                    and record["identity"]["rung"] == spec.rung
                    and record["outcome"]["status"] == "failed"
                ):
                    failed_retries.append(record)
            if failed_retries:
                previous = max(failed_retries, key=lambda item: item["time"]["end"]["utc"])
                previous_errors = previous["brief_and_inputs"].get("previous_errors", [])
                if not spec.previous_errors or list(spec.previous_errors) == previous_errors:
                    raise Stop("retry_correction_required", "setup_failure")
            if spec.rung > 0 and failures >= 3:
                raise Stop("rung_paused", "setup_failure")
            if spec.mode == "day":
                keys = ["approval:" + spec.approval.reference]
                try:
                    db.execute("INSERT INTO reservations VALUES (?,?)", (keys[0], spec.attempt_id))
                except sqlite3.IntegrityError:
                    raise Stop("approval_used", "setup_failure") from None

    def reserve_request(self, spec, now, prompt):
        # Night fingerprint persists across crashes and unscored practice attempts.
        scope = night_key(now) if spec.mode == "night" else spec.attempt_id
        key = "request:" + digest([scope, prompt])
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._has_unreleased_staged_request(db, spec.attempt_id):
                raise Stop("upstream_release_unproven", "setup_failure")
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
                event["kind"] == "network_policy" and event["data"].get("mode") == "staged-pascal-mock-only"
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
            elif kind == "checker":
                record["checker"] = data
                if data.get("version") == "p3-deterministic-v1":
                    record["local_only_proof"]["page_checker"] = data.get("private_round")
            elif kind == "elapsed":
                record["resources"]["elapsed_seconds"] = data
            elif kind == "network_policy":
                if "mode" in data:
                    record["local_only_proof"]["mode"] = data["mode"]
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
        record["written_grade"] = f"{outcome}: {reason}. " + (
            (
                "The deterministic browser checks passed; see the private checker round."
                if record["checker"]["version"] == "p3-deterministic-v1"
                else "The deterministic P1 service checks passed; no page was built or judged."
            )
            if outcome == "passed"
            else f"The run stopped at {reason}; inspect the recorded inputs and trace before retrying."
        )
        record["report"] = summary(record)
        with self.connect() as db:
            db.execute(
                "UPDATE attempts SET terminal=? WHERE id=? AND terminal IS NULL", (encode(record), attempt_id)
            )
        return self.read(attempt_id)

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
                    staged = record["local_only_proof"]["mode"] == "staged-pascal-mock-only"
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
