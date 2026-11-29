"""The untrained diagnostician pilot as three Nightshift night jobs per task.

`pilot-arm` runs one arm of one task through the existing runner, review loop,
Hermes builder route and browser checker:

- single: the builder's first draft, checked once;
- solo: checker failures go straight to the builder for one repair round;
- full: the 9B reviewer's two-line note goes to the builder for one repair
  round. The 27B builder and the 9B reviewer are never loaded together.

`pilot-jobs` renders the three jobs for one task, with the same time budget
each, and can submit them through Nightshift's own submit command. Neither
command is run against a live service by the test suite.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .contracts import Approval, Limits, Review, Spec
from .model_swap import ModelSwap
from .nightshift import Tenant, job_toml, read_schedule, rung_binding
from .pascal.activity import Activity, Monitor, PriorityHost
from .pascal.builders import BUILDER_IDENTITIES, select_builder_profile
from .pascal.gateway import HermesGateway
from .pascal.profile import Profile
from .records import Records
from .review import ReviewLoop
from .reviewer_live import DEFAULT_ENDPOINT, _write_private, installed_digest, ollama_version
from .reviewer_ollama import PILOT_REVIEWER_MODELS, OllamaReviewer
from .runner import Services, run_attempt
from .shelf import Shelf

REPOSITORY = Path(__file__).resolve().parents[1]
ARMS = ("single", "solo", "full")
BUILDER = "dflash2-27b"
REVIEWER = "qwen3.5:9b-nvfp4-64k"
PILOT = "diagnostician-untrained-v1"
# Same budget for every arm. Three arms fill the 120-minute nightly live
# builder budget that a single P5 attempt would otherwise use.
ARM_SECONDS = 2400
JOB_CAP_MINUTES = 50  # The arm's 40 minutes plus setup, browser preflight and cleanup.
PEAK_GIB = 30  # One model at a time; the tenant refuses more than 30.
BUILDER_STEPS = 4
REQUEST_SECONDS = 900
TOOL_CALLS = 200
REPAIR_ROUNDS = {"single": 0, "solo": 1, "full": 1}
assert REVIEWER in PILOT_REVIEWER_MODELS


@dataclass
class Environment:
    """Every outside boundary pilot-arm touches, so tests can stand each one in."""

    clock: object
    host: object
    rules: object
    schedule: object  # callable returning a Nightshift occupancy snapshot
    read_idle: object  # callable returning seconds since last input, or None for macOS
    browser: object  # callable(records, attempt_id, bundle) -> BrowserChecker-like
    tools: object  # callable(workspace) -> confined page tools


def add_arm_arguments(parser):
    parser.add_argument("--arm", required=True, choices=ARMS)
    parser.add_argument("--brief-file", type=Path, required=True)
    parser.add_argument("--brief-sha256", required=True, help="the brief's approved hash")
    parser.add_argument("--theme", default="diagnostician pilot")
    parser.add_argument("--seed", required=True, help="this arm's own recorded seed")
    parser.add_argument("--approval-reference", required=True, help="captain approval, recorded verbatim")
    parser.add_argument("--ollama-version", required=True, help="the one pinned Ollama version to accept")
    parser.add_argument("--ollama-endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--records", type=Path, default=os.environ.get("PLAYGROUND_RECORDS"))
    parser.add_argument(
        "--nightshift-checkout", type=Path, default=os.environ.get("PLAYGROUND_NIGHTSHIFT_CHECKOUT")
    )
    parser.add_argument(
        "--nightshift-config", type=Path, default=os.environ.get("PLAYGROUND_NIGHTSHIFT_CONFIG")
    )
    parser.add_argument("--browser-config", type=Path, default=os.environ.get("PLAYGROUND_BROWSER_CONFIG"))
    parser.add_argument("--profile-source", type=Path, default=os.environ.get("PLAYGROUND_PROFILE_SOURCE"))
    parser.add_argument("--hermes-endpoint", default=os.environ.get("PLAYGROUND_HERMES_ENDPOINT"))
    parser.add_argument("--hermes-key-file", type=Path, default=os.environ.get("PLAYGROUND_HERMES_KEY_FILE"))


def add_jobs_arguments(parser):
    parser.add_argument("--brief-file", type=Path, required=True)
    parser.add_argument("--task", required=True, help="short task name used in job ids")
    parser.add_argument("--theme", default="diagnostician pilot")
    parser.add_argument("--approval-reference", required=True, help="captain approval, recorded verbatim")
    parser.add_argument("--ollama-version", required=True, help="the one pinned Ollama version to accept")
    parser.add_argument("--records", type=Path, default=os.environ.get("PLAYGROUND_RECORDS"))
    parser.add_argument("--submit", action="store_true", help="submit through python3 -m nightshift.submit")
    parser.add_argument(
        "--nightshift-checkout", type=Path, default=os.environ.get("PLAYGROUND_NIGHTSHIFT_CHECKOUT")
    )
    parser.add_argument(
        "--nightshift-config", type=Path, default=os.environ.get("PLAYGROUND_NIGHTSHIFT_CONFIG")
    )


def _slug(value):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    if not slug or len(slug) > 48:
        raise SystemExit("--task must name the task in 1 to 48 letters, digits or dashes")
    return slug


def _require(args, names):
    for name in names:
        if not getattr(args, name):
            raise SystemExit(f"--{name.replace('_', '-')} (or its PLAYGROUND_ variable) is required")


def _private_file(path, what):
    """A regular file owned by this user, readable by nobody else, outside the repository."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{what} must be a regular file")
    resolved = path.resolve()
    hermes_home = Path.home() / ".hermes"
    if resolved.is_relative_to(REPOSITORY) or resolved.is_relative_to(hermes_home.resolve()):
        raise ValueError(f"{what} must be outside the repository and the Hermes home")
    info = resolved.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError(f"{what} must be private to its owner")
    return resolved


def read_key(path):
    """The Playground profile's API key, from an explicit private file. No Hermes state is read."""
    key = _private_file(path, "Hermes key file").read_text().strip()
    if not key or "\n" in key:
        raise ValueError("Hermes key file must hold one key")
    return key


def live_environment(args):
    """Wire the real clock, host, Nightshift readers, browser and page tools. Starts nothing."""
    from importlib import import_module

    from .live_host import LiveClock, MacHost
    from .nightshift import NightshiftRules
    from .reviewer_live import browser_factory
    from .sandbox import FileTools

    checkout = Path(args.nightshift_checkout).resolve(strict=True)
    sys.path.insert(0, str(checkout))
    config = import_module("nightshift.lib.config").load_config(args.nightshift_config)
    client = import_module("nightshift.lib.ollama").client_from_config(config)
    clock = LiveClock()
    return Environment(
        clock,
        MacHost(clock),
        NightshiftRules(config, clock, client),
        lambda: read_schedule(checkout, monotonic=clock.monotonic),
        None,
        browser_factory(json.loads(Path(args.browser_config).read_text())),
        lambda workspace: FileTools(workspace, Shelf()),
    )


def arm_review(arm, reviewer):
    """The bound review configuration for one pilot arm."""
    rounds = REPAIR_ROUNDS[arm] + 1
    identity = ((reviewer.model, reviewer.model_digest),)
    full = arm == "full"
    return Review(
        arm,
        builder_requests=BUILDER_STEPS * rounds,
        reviewer_requests=1 if full else 0,
        reviewer_profile_hash=reviewer.profile_hash if full else None,
        reviewer_models=identity if full else (),
        comparison_reviewer_models=() if full else identity,
        comparison_reviewer_profile_hash=None if full else reviewer.profile_hash,
        builder_steps=BUILDER_STEPS,
        repair_rounds=REPAIR_ROUNDS[arm],
    )


def arm_spec(*, attempt_id, arm, brief, theme, seed, reference, now, dawn, builder, reviewer, settings):
    review = arm_review(arm, reviewer)
    config = builder.profile.config
    spec = Spec(
        attempt_id,
        "night",
        0,
        theme,
        brief,
        "playground",
        builder.profile.hash,
        builder.models,
        now,
        dawn,
        Limits(
            # The same caps for every arm: the full arm's one reviewer request
            # fits inside them, and its swaps share the same clock.
            requests=BUILDER_STEPS * 2 + 1,
            tool_calls=TOOL_CALLS,
            reply_tokens=config["model"]["reply_tokens"],
            request_seconds=REQUEST_SECONDS,
            tool_seconds=30,
            elapsed_seconds=ARM_SECONDS,
            tool_gib=config["tool_gib"],
        ),
        skill_hashes=Shelf().hashes(),
        effective_settings=tuple(sorted({**settings, "seed": seed, "pilot": PILOT}.items())),
        review=review,
    )
    return replace(spec, approval=Approval(reference, now, "captain", rung_binding(spec)))


def _summary(record):
    review = record.get("review") or {}
    return {
        "attempt_id": record["identity"]["attempt_id"],
        "arm": review.get("arm"),
        "outcome": record["outcome"],
        "rounds": [
            {
                "round": entry.get("round"),
                "failed": entry.get("failed"),
                "fixed": entry.get("fixed"),
                "broke": entry.get("broke"),
                "after_reviewer_note": entry.get("after_reviewer_note"),
                "reviewer_status": (entry.get("reviewer") or {}).get("status"),
                "swap": entry.get("swap"),
            }
            for entry in review.get("rounds", [])
        ],
        "stop": review.get("stop"),
        "elapsed_seconds": record["resources"].get("elapsed_seconds"),
    }


def run_arm(args, env, records):
    """Run one pilot arm for one task. Returns the summary and where it was written."""
    attempt_id = f"pilot-{args.arm}-{time.time_ns()}"
    summary = {
        "kind": "diagnostician_pilot_arm",
        "attempt_id": attempt_id,
        "arm": args.arm,
        "completed": False,
    }

    def done(reason, **extra):
        summary.update(reason=reason, **extra)
        return summary, _write_private(records.root, "pilot", attempt_id, summary)

    try:
        brief = _private_file(args.brief_file, "brief file").read_text()
        if hashlib.sha256(brief.encode()).hexdigest() != args.brief_sha256:
            return done("brief_changed")
        summary["ollama_version"] = version = ollama_version(args.ollama_endpoint)
        if version != args.ollama_version:
            return done("version_mismatch")
        builder_model = BUILDER_IDENTITIES[BUILDER].model
        # The swap unloads the builder from this Ollama, so it must be installed here.
        builder_digest = installed_digest(args.ollama_endpoint, builder_model)
        reviewer = OllamaReviewer(
            args.ollama_endpoint, REVIEWER, installed_digest(args.ollama_endpoint, REVIEWER)
        )
        profiles = records.root / "pilot-profiles"
        profiles.mkdir(mode=0o700, exist_ok=True)
        staged = Profile(args.profile_source).stage(profiles / attempt_id)
        selected = select_builder_profile(staged, BUILDER)
        activity = Activity()
        gateway = HermesGateway(selected, activity, args.hermes_endpoint, read_key(args.hermes_key_file))
        spec = arm_spec(
            attempt_id=attempt_id,
            arm=args.arm,
            brief=brief,
            theme=args.theme,
            seed=args.seed,
            reference=args.approval_reference,
            now=env.clock.now(),
            dawn=env.clock.next_civil("06:00"),
            builder=gateway,
            reviewer=reviewer,
            settings={
                "brief_sha256": args.brief_sha256,
                "ollama_version": version,
                "builder_ollama_digest": builder_digest,
                "builder_identity": BUILDER,
            },
        )
        tenant = Tenant(env.clock, env.host, env.rules, env.schedule, spec, peak_gib=PEAK_GIB)
        admitted, _ = tenant.prepare([sys.executable, "-m", "playground", "pilot-arm", "--arm", args.arm])
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        return done(
            "not_admitted" if reason else "setup_error", error=reason or f"{type(exc).__name__}: {exc}"
        )
    workspace = records.root / "pilot-pages" / attempt_id
    full = args.arm == "full"
    services = Services(
        env.clock,
        PriorityHost(tenant, activity),
        gateway,
        env.tools(workspace),
        env.browser(records, attempt_id, workspace),
        activity_monitor=Monitor(activity, read_idle=env.read_idle),
        reviewer=reviewer,
        swap=ModelSwap(args.ollama_endpoint, builder_model, REVIEWER),
    )
    try:
        record = run_attempt(admitted, ReviewLoop(), services, records)
    finally:
        services.activity_monitor.close()
        gateway.close()
    return done("completed", completed=True, **_summary(record))


def render_jobs(args, records):
    """Three jobs for one task: the same cap, estimate and peak; each arm its own seed."""
    brief_path = _private_file(args.brief_file, "brief file")
    brief = brief_path.read_text()
    sha = hashlib.sha256(brief.encode()).hexdigest()
    task = _slug(args.task)
    tasks = records.root / "pilot-tasks"
    tasks.mkdir(mode=0o700, exist_ok=True)
    copy = tasks / f"{sha}.txt"
    if not copy.exists():
        fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(brief)
    elif copy.read_text() != brief:
        raise ValueError("private brief copy differs from its hash")
    builder = BUILDER_IDENTITIES[BUILDER].model
    jobs = []
    for arm in ARMS:
        seed = f"{task}-{arm}-{secrets.token_hex(8)}"
        argv = [
            "python3",
            "-m",
            "playground",
            "pilot-arm",
            "--arm",
            arm,
            "--brief-file",
            str(copy),
            "--records",
            str(records.root),
            "--brief-sha256",
            sha,
            "--theme",
            args.theme,
            "--seed",
            seed,
            "--ollama-version",
            args.ollama_version,
            "--approval-reference",
            args.approval_reference,
        ]
        job = {
            "project": "pascals-playground",
            "id": f"pilot-{task}-{arm}",
            "command": ["/bin/zsh", "-lc", 'cd "$PLAYGROUND_REPO" && exec ' + shlex.join(argv)],
            "duration_cap_min": JOB_CAP_MINUTES,
            "estimate_min": ARM_SECONDS // 60,
            "peak_gb": PEAK_GIB,
            "models": [builder, REVIEWER] if arm == "full" else [builder],
            "priority": "playground",
            "on_preempt": "kill-safe",
            "grace_s": 2,
        }
        jobs.append({"arm": arm, "seed": seed, "job": job})
    return jobs


def write_jobs(jobs, records):
    folder = records.root / "pilot-jobs"
    folder.mkdir(mode=0o700, exist_ok=True)
    paths = []
    for item in jobs:
        path = folder / f"{item['job']['id']}-{time.time_ns()}.toml"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(job_toml({"job": item["job"]}))
        paths.append(path)
    return paths


def submit_jobs(paths, checkout, config, *, runner=subprocess.run):
    """Submit each rendered job through Nightshift's own command, as P5 does."""
    checkout = Path(checkout).resolve(strict=True)
    config = Path(config).resolve(strict=True)
    if not checkout.is_dir() or not config.is_file():
        raise ValueError("explicit Nightshift checkout and config required")
    outputs = []
    for path in paths:
        result = runner(
            ["python3", "-m", "nightshift.submit", str(path), "--config", str(config)],
            cwd=checkout,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Nightshift rejected {path.name}: {result.stderr.strip()}")
        outputs.append(result.stdout)
    return outputs


def main(args, env=None, *, runner=subprocess.run):
    _require(args, ["records"])
    records = Records(args.records, REPOSITORY)
    if args.command == "pilot-arm":
        _require(
            args,
            [
                "nightshift_checkout",
                "nightshift_config",
                "browser_config",
                "profile_source",
                "hermes_endpoint",
                "hermes_key_file",
            ],
        )
        result, path = run_arm(args, env or live_environment(args), records)
        print(json.dumps({**result, "written_to": str(path)}, indent=2, sort_keys=True, default=str))
        return 0 if result["completed"] else 1
    jobs = render_jobs(args, records)
    paths = write_jobs(jobs, records)
    output = {
        "jobs": [
            {"arm": item["arm"], "seed": item["seed"], "file": str(path), "job": item["job"]}
            for item, path in zip(jobs, paths)
        ],
        "submitted": False,
    }
    if args.submit:
        _require(args, ["nightshift_checkout", "nightshift_config"])
        output["nightshift"] = submit_jobs(
            paths, args.nightshift_checkout, args.nightshift_config, runner=runner
        )
        output["submitted"] = True
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0
