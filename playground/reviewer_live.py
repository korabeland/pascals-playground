"""Runnable reviewer canary and one reviewer calibration night.

`reviewer-canary` proves that killing the owned worker really stops an Ollama
inference on a pinned Ollama version. `reviewer-calibrate` runs the six rung 0
fixtures for one reviewer model through the existing runner, guard and
calibration adapter. Neither command is run by tests against a real Ollama.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import multiprocessing
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from .contracts import Approval, Limits, Review, Spec
from .fakes import FakeGateway, FakeTools
from .gates import Guard, Lease, Stop
from .live_host import LiveClock, MacHost
from .nightshift import Tenant, read_schedule, rung_binding
from .pascal.activity import Activity, Monitor, PriorityHost
from .records import Records
from .review import CALIBRATION_FIXTURES, Calibration, calibration_cases, p3_observe
from .reviewer_ollama import APPROVED_MODELS, OllamaReviewer
from .runner import Services, _kill_owned_group, _reviewer_supervisor_refusal, run_attempt

REPOSITORY = Path(__file__).resolve().parents[1]
DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
PEAK_GIB = 30  # The P5 job declares 30 GiB and the tenant refuses more.
CALIBRATION_SECONDS = 3600
CANARY_SECONDS = 900
RELEASE_SECONDS = 2  # The existing cancellation target: stopped within two seconds.
SETTLE_SECONDS = 2
LOAD_SECONDS = 240
CANARY_PROMPT = "Write the whole numbers from 1 to 400, one per line, and nothing else."
CANARY_CAP = 400  # The adapter's own reply ceiling.


@dataclass
class Environment:
    """Every outside boundary the commands touch, so tests can stand each one in."""

    clock: object
    host: object
    rules: object
    schedule: object  # callable returning a Nightshift occupancy snapshot, or None
    read_idle: object  # callable returning seconds since last input, or None for macOS
    browser: object  # callable(records, attempt_id, bundle) -> BrowserChecker-like
    fixtures: Path


def add_arguments(parser):
    parser.add_argument("--records", type=Path, default=os.environ.get("PLAYGROUND_RECORDS"))
    parser.add_argument("--model", required=True, choices=sorted(APPROVED_MODELS))
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--ollama-version", required=True, help="the one pinned Ollama version to accept")
    parser.add_argument("--approval-reference", required=True, help="captain approval, recorded verbatim")
    parser.add_argument(
        "--nightshift-checkout", type=Path, default=os.environ.get("PLAYGROUND_NIGHTSHIFT_CHECKOUT")
    )
    parser.add_argument(
        "--nightshift-config", type=Path, default=os.environ.get("PLAYGROUND_NIGHTSHIFT_CONFIG")
    )
    parser.add_argument("--browser-config", type=Path, default=os.environ.get("PLAYGROUND_BROWSER_CONFIG"))


def add_calibrate_arguments(parser):
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--canary", action="store_true", help="run the cancellation canary first")
    group.add_argument(
        "--canary-record", type=Path, help="a passing canary record for this model and version"
    )


def browser_factory(host_config):
    """The real browser checker for one approved host, as the calibration worker builds it."""

    def browser(records, attempt_id, bundle):
        from .checker import BrowserChecker

        return BrowserChecker(host=host_config, bundle=bundle, records=records, attempt_id=attempt_id, rung=0)

    return browser


def live_environment(args):
    """Wire the real clock, host, Nightshift readers and browser host. Starts nothing."""
    from importlib import import_module

    required = ["records", "nightshift_checkout", "nightshift_config"]
    if args.command == "reviewer-calibrate":
        required.append("browser_config")
    for name in required:
        if not getattr(args, name):
            raise SystemExit(f"--{name.replace('_', '-')} (or its PLAYGROUND_ variable) is required")
    checkout = Path(args.nightshift_checkout).resolve(strict=True)
    sys.path.insert(0, str(checkout))
    from .nightshift import NightshiftRules

    config = import_module("nightshift.lib.config").load_config(args.nightshift_config)
    client = import_module("nightshift.lib.ollama").client_from_config(config)
    clock = LiveClock()
    browser = (
        browser_factory(json.loads(Path(args.browser_config).read_text()))
        if args.command == "reviewer-calibrate"
        else None
    )

    return Environment(
        clock,
        MacHost(clock),
        NightshiftRules(config, clock, client),
        lambda: read_schedule(checkout, monotonic=clock.monotonic),
        None,
        browser,
        REPOSITORY / "tests" / "fixtures",
    )


def _port(endpoint):
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or not 1024 <= parsed.port <= 65535
        or parsed.path not in ("", "/")
    ):
        raise ValueError("endpoint must be an explicit loopback Ollama URL")
    return parsed.port


def _get(endpoint, path, timeout=2):
    connection = http.client.HTTPConnection("127.0.0.1", _port(endpoint), timeout=timeout)
    try:
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        data = response.read(262_144)
        if response.status != 200:
            raise ValueError(f"{path} returned {response.status}")
        return json.loads(data)
    finally:
        connection.close()


def ollama_version(endpoint):
    version = _get(endpoint, "/api/version").get("version")
    if not isinstance(version, str) or not version:
        raise ValueError("Ollama reported no version")
    return version


def installed_digest(endpoint, model):
    matches = [entry for entry in _get(endpoint, "/api/tags").get("models", []) if entry.get("name") == model]
    if len(matches) != 1 or not isinstance(matches[0].get("digest"), str) or not matches[0]["digest"]:
        raise ValueError("approved Ollama reviewer is absent or ambiguous")
    return matches[0]["digest"]


def resident(endpoint, model, timeout=2):
    """Whether Ollama still holds this model in memory. keep_alive 0 unloads it when work ends."""
    return any(
        isinstance(entry, dict) and model in (entry.get("name"), entry.get("model"))
        for entry in _get(endpoint, "/api/ps", timeout=timeout).get("models", [])
    )


def _slug(model):
    return re.sub(r"[^A-Za-z0-9]+", "-", model).strip("-")


def _write_private(root, directory, name, payload):
    folder = Path(root) / directory
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / f"{name}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True, default=str)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path


def _spec(env, *, attempt_id, model, digest, reviewer, requests, seconds, reference, settings):
    now, dawn = env.clock.now(), env.clock.next_civil("06:00")
    review = Review(
        "calibration",
        builder_requests=0,
        reviewer_requests=requests,
        reviewer_profile_hash=reviewer.profile_hash,
        reviewer_models=((model, digest),),
    )
    spec = Spec(
        attempt_id,
        "night",
        0,
        "reviewer calibration",
        "six deliberately broken rung 0 pages",
        "reviewer-calibration",
        reviewer.profile_hash,
        ((model, digest),),
        now,
        dawn,
        Limits(
            requests=requests,
            tool_calls=1,
            reply_tokens=400,
            request_seconds=120,
            tool_seconds=30,
            elapsed_seconds=seconds,
            tool_gib=1,
        ),
        effective_settings=tuple(sorted(settings.items())),
        review=review,
    )
    return replace(spec, approval=Approval(reference, now, "captain", rung_binding(spec)))


def _command(args):
    return [sys.executable, "-m", "playground", args.command, "--model", args.model]


def _canary_worker(connection, reviewer, deadline, supervisor_pid):
    os.setsid()
    orphan_stop = threading.Event()

    def watch_supervisor():
        while not orphan_stop.wait(0.05):
            if os.getppid() != supervisor_pid:
                try:
                    os.killpg(os.getpid(), signal.SIGKILL)
                except ProcessLookupError:
                    os.kill(os.getpid(), signal.SIGKILL)
                return

    threading.Thread(target=watch_supervisor, daemon=True).start()
    try:
        connection.send(("ready", None))
        connection.recv()  # The parent owns this process group before any request starts.
        reviewer.begin("canary-1", CANARY_PROMPT, CANARY_CAP, deadline)
        reply = reviewer.poll("canary-1")
        connection.send(("done", getattr(reply, "problem", "no_reply")))
    finally:
        orphan_stop.set()
        connection.close()


def run_canary(args, env, records):
    """Start one real reviewer request, kill its owned worker and watch Ollama.

    Passes only if the model leaves Ollama's resident list within two seconds of
    the kill, the request had not finished by then, and the Ollama version is the
    pinned one. Returns the private record and where it was written.
    """
    attempt_id = f"canary-{_slug(args.model)}-{time.time_ns()}"
    record = {
        "kind": "reviewer_canary",
        "attempt_id": attempt_id,
        "model": args.model,
        "pinned_version": args.ollama_version,
        "approval_reference": args.approval_reference,
        "started": env.clock.now().isoformat(),
        "passed": False,
        "reason": "not_run",
    }

    def done(reason, **extra):
        record.update(reason=reason, passed=reason == "release_proven", **extra)
        record["finished"] = env.clock.now().isoformat()
        return record, _write_private(records.root, "reviewer-canary", attempt_id, record)

    try:
        record["ollama_version"] = ollama_version(args.endpoint)
        if record["ollama_version"] != args.ollama_version:
            return done("version_mismatch")
        record["model_digest"] = digest = installed_digest(args.endpoint, args.model)
        reviewer = OllamaReviewer(args.endpoint, args.model, digest)
        spec = _spec(
            env,
            attempt_id=attempt_id,
            model=args.model,
            digest=digest,
            reviewer=reviewer,
            requests=1,
            seconds=CANARY_SECONDS,
            reference=args.approval_reference,
            settings={"purpose": "cancellation canary", "ollama_version": record["ollama_version"]},
        )
        tenant = Tenant(env.clock, env.host, env.rules, env.schedule, spec, peak_gib=PEAK_GIB)
        tenant.prepare(_command(args))
        activity = Activity()
        monitor = Monitor(activity, read_idle=env.read_idle)
        services = SimpleNamespace(clock=env.clock, host=PriorityHost(tenant, activity))
        guard = Guard(
            spec,
            env.clock,
            services.host,
            FakeGateway(env.clock, spec.profile_hash, spec.models),
            lambda *_: None,
            Lease(),
            reviewer,
        )
    except Stop as stop:
        return done("not_admitted", stop_reason=stop.reason)
    except Exception as exc:
        return done("setup_error", error=f"{type(exc).__name__}: {exc}")

    ctx = multiprocessing.get_context("fork")
    parent, child = ctx.Pipe()
    started = time.monotonic()
    supervisor_pid = os.getpid()
    process = ctx.Process(target=_canary_worker, args=(child, reviewer, started + 120, supervisor_pid))
    sampled_at, ready, cancel_at = started, False, None
    try:
        process.start()
        child.close()
        ready = parent.recv()[0] == "ready"
        monitor.start()
        try:
            # The existing admission guard: night window, captain, protected jobs,
            # memory, awake budget and the time left before 06:00 for this cap.
            guard.check(admission=True)
        except Stop as stop:
            _kill_owned_group(process, ready)
            return done("not_admitted", stop_reason=stop.reason)
        parent.send("go")

        def request_completed():
            if not parent.poll():
                return False
            try:
                message = parent.recv()
            except EOFError:
                return False
            return isinstance(message, tuple) and bool(message) and message[0] == "done"

        def watch(until):
            """Wait until the deadline while keeping the guard live. Returns a stop reason."""
            nonlocal sampled_at
            while time.monotonic() < until:
                _, reason, _, _, sampled_at = _reviewer_supervisor_refusal(
                    services, spec, activity, sampled_at, guard.swaps, False, lambda *_: None, lambda: None
                )
                if reason:
                    return reason
                if request_completed():
                    return "request_finished_before_cancel"
                if not process.is_alive():
                    return "worker_exited_early"
                time.sleep(0.1)
            if request_completed():
                return "request_finished_before_cancel"
            if not process.is_alive():
                return "worker_exited_early"
            return None

        loaded_at = None
        while loaded_at is None:
            stop = watch(min(time.monotonic() + 0.5, started + LOAD_SECONDS))
            if stop is None and resident(args.endpoint, args.model):
                loaded_at = time.monotonic() - started
            elif stop is not None or time.monotonic() >= started + LOAD_SECONDS:
                _kill_owned_group(process, ready)
                return done(stop or "model_never_loaded", seconds_to_load=None)
        stop = watch(time.monotonic() + SETTLE_SECONDS)
        if stop is not None:
            _kill_owned_group(process, ready)
            return done(stop, seconds_to_load=loaded_at)
        if request_completed():
            _kill_owned_group(process, ready)
            return done("request_finished_before_cancel", seconds_to_load=loaded_at)
        if not process.is_alive():
            _kill_owned_group(process, ready)
            return done("worker_exited_early", seconds_to_load=loaded_at)
        cancel_at = time.monotonic()
        _kill_owned_group(process, ready)
        if request_completed():
            return done("request_finished_before_cancel", seconds_to_load=loaded_at)
        released_after = None
        release_deadline = cancel_at + RELEASE_SECONDS
        while time.monotonic() < release_deadline:
            remaining = release_deadline - time.monotonic()
            if remaining <= 0:
                break
            absent = not resident(args.endpoint, args.model, timeout=remaining)
            observed_at = time.monotonic()
            if absent and observed_at <= release_deadline:
                released_after = observed_at - cancel_at
                break
            if observed_at >= release_deadline:
                break
            time.sleep(min(0.05, release_deadline - observed_at))
        facts = {
            "seconds_to_load": loaded_at,
            "settle_seconds": SETTLE_SECONDS,
            "seconds_from_kill_to_unload": released_after,
            "release_limit_seconds": RELEASE_SECONDS,
            "proof": "model absent from /api/ps after the owned worker was killed; keep_alive 0",
        }
        if released_after is None:
            return done("inference_not_proven_stopped", **facts)
        return done("release_proven", **facts)
    except Exception as exc:
        if process.is_alive():
            _kill_owned_group(process, ready)
        return done("canary_error", error=f"{type(exc).__name__}: {exc}")
    finally:
        try:
            if process.pid is not None:
                if process.is_alive():
                    _kill_owned_group(process, ready)
                else:
                    process.join(timeout=2)
        finally:
            monitor.close()


class LiveCalibration:
    """Render the six broken pages with the real checker, then run the existing adapter.

    The rendering happens inside the attempt worker, so the parent supervisor
    keeps watching captain activity, protected jobs, memory and the deadline
    while the browser works, and the guard is consulted before each page.
    """

    def __init__(self, env, records, attempt_id, root):
        self.env, self.records, self.attempt_id, self.root = env, records, attempt_id, Path(root)

    def drive(self, attempt):
        def make_checker(bundle):
            # The checker reads this attempt's own record for its runner evidence.
            checker = self.env.browser(self.records, self.attempt_id, bundle)
            if not checker.setup():
                raise Stop("setup_failed", "setup_failure")
            return checker

        observe = p3_observe(make_checker)

        def guarded(bundle, case):
            attempt.guard.check(request=True)
            result = observe(bundle, case)
            if result.get("status") == "setup_failure":
                raise Stop("checker_setup_failure", "setup_failure")
            return result

        cases = calibration_cases(self.env.fixtures, self.root, guarded)
        attempt.emit(
            "calibration_observation",
            [{k: case[k] for k in ("name", "checks", "findings", "screenshots")} for case in cases],
        )
        attempt.guard.check(request=True)
        return Calibration(cases).drive(attempt)


def _load_canary(path, args, version, digest):
    data = json.loads(Path(path).read_text())
    ok = (
        data.get("kind") == "reviewer_canary"
        and data.get("passed") is True
        and data.get("model") == args.model
        and data.get("model_digest") == digest
        and data.get("ollama_version") == version == args.ollama_version
    )
    return data if ok else None


def run_calibration(args, env, records):
    """One calibration night for one reviewer model. Returns the summary and its path."""
    attempt_id = f"reviewer-calibration-{_slug(args.model)}-{time.time_ns()}"
    summary = {
        "kind": "reviewer_calibration_night",
        "attempt_id": attempt_id,
        "model": args.model,
        "pinned_version": args.ollama_version,
        "completed": False,
    }

    def done(reason, **extra):
        summary.update(reason=reason, **extra)
        return summary, _write_private(records.root, "reviewer-calibration", attempt_id, summary)

    try:
        summary["ollama_version"] = version = ollama_version(args.endpoint)
        if version != args.ollama_version:
            return done("version_mismatch")
        summary["model_digest"] = digest = installed_digest(args.endpoint, args.model)
    except Exception as exc:
        return done("setup_error", error=f"{type(exc).__name__}: {exc}")
    if args.canary:
        canary, canary_path = run_canary(args, env, records)
        summary["canary_record"] = str(canary_path)
        if not canary["passed"]:
            return done("canary_failed", canary_reason=canary["reason"])
    else:
        canary_path = Path(args.canary_record)
        canary = _load_canary(canary_path, args, version, digest)
        summary["canary_record"] = str(canary_path)
        if canary is None:
            return done("canary_record_rejected")
    canary_sha = hashlib.sha256(canary_path.read_bytes()).hexdigest()
    try:
        reviewer = OllamaReviewer(args.endpoint, args.model, digest)
        spec = _spec(
            env,
            attempt_id=attempt_id,
            model=args.model,
            digest=digest,
            reviewer=reviewer,
            requests=len(CALIBRATION_FIXTURES),
            seconds=CALIBRATION_SECONDS,
            reference=args.approval_reference,
            settings={"canary_record_sha256": canary_sha, "ollama_version": version},
        )
        tenant = Tenant(env.clock, env.host, env.rules, env.schedule, spec, peak_gib=PEAK_GIB)
        admitted, _ = tenant.prepare(_command(args))
    except Stop as stop:
        return done("not_admitted", stop_reason=stop.reason)
    except Exception as exc:
        return done("setup_error", error=f"{type(exc).__name__}: {exc}")
    activity = Activity()
    root = Path(records.root) / "calibration-pages" / attempt_id
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    bundle = root / "service-bundle"
    bundle.mkdir(parents=True, exist_ok=True, mode=0o700)
    (bundle / "index.html").write_text("<!doctype html><title>service bundle</title>")
    services = Services(
        env.clock,
        PriorityHost(tenant, activity),
        FakeGateway(env.clock, admitted.profile_hash, admitted.models),
        FakeTools(env.clock),
        env.browser(records, attempt_id, bundle),
        activity_monitor=Monitor(activity, read_idle=env.read_idle),
        reviewer=reviewer,
    )
    actions = LiveCalibration(env, records, attempt_id, root / "cases")
    try:
        record = run_attempt(admitted, actions, services, records)
    finally:
        services.activity_monitor.close()
    calibration = (record.get("review") or {}).get("calibration")
    outcome = record["outcome"]
    return done(
        "completed" if calibration else "aborted",
        completed=calibration is not None,
        outcome=outcome,
        checker_version=services.checker.version,
        reviewer_profile_hash=reviewer.profile_hash,
        auto_screen={
            "caught": calibration["caught"],
            "of": calibration["of"],
            "bar": calibration["bar"],
            "passed": calibration["passed"],
            "note": "automatic word match only; lab confirms real catches and signs off",
        }
        if calibration
        else None,
        fixtures=[
            {"fixture": c["fixture"], "status": c["status"], "caught": c["caught"], "note": c["note"]}
            for c in calibration["cases"]
        ]
        if calibration
        else [],
        private_record=str(records.root / "attempts.sqlite3"),
    )


def main(args, env=None):
    records = Records(args.records, REPOSITORY)
    env = env or live_environment(args)
    if args.command == "reviewer-canary":
        result, path = run_canary(args, env, records)
        ok = result["passed"]
    else:
        result, path = run_calibration(args, env, records)
        ok = result["completed"]
    print(json.dumps({**result, "written_to": str(path)}, indent=2, sort_keys=True, default=str))
    return 0 if ok else 1
