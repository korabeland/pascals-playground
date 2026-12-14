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
from .private_gateway import HermesRuntime, PrivateGateway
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

# The seven plain settings a night job needs. The one settings file may hold
# these and nothing else; no secret belongs in it.
ENV_KEYS = (
    "PLAYGROUND_REPO",
    "PLAYGROUND_RECORDS",
    "PLAYGROUND_NIGHTSHIFT_CHECKOUT",
    "PLAYGROUND_NIGHTSHIFT_CONFIG",
    "PLAYGROUND_BROWSER_CONFIG",
    "PLAYGROUND_PROFILE_SOURCE",
    "PLAYGROUND_HERMES_CHECKOUT",
)
# Command-line option -> its setting, for the options that have one.
SETTING_OPTIONS = {
    "records": "PLAYGROUND_RECORDS",
    "nightshift_checkout": "PLAYGROUND_NIGHTSHIFT_CHECKOUT",
    "nightshift_config": "PLAYGROUND_NIGHTSHIFT_CONFIG",
    "browser_config": "PLAYGROUND_BROWSER_CONFIG",
    "profile_source": "PLAYGROUND_PROFILE_SOURCE",
    "hermes_checkout": "PLAYGROUND_HERMES_CHECKOUT",
}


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
    gateway: object  # callable(selected profile, args) -> the arm's private Hermes gateway


ENV_FILE_HELP = "settings file of PLAYGROUND_* lines; each generated job loads it before it starts"


def add_arm_arguments(parser):
    parser.add_argument("--arm", required=True, choices=ARMS)
    parser.add_argument("--brief-file", type=Path, required=True)
    parser.add_argument("--brief-sha256", required=True, help="the brief's approved hash")
    parser.add_argument("--theme", default="diagnostician pilot")
    parser.add_argument("--seed", required=True, help="this arm's own recorded seed")
    parser.add_argument("--approval-reference", required=True, help="captain approval, recorded verbatim")
    parser.add_argument("--ollama-version", required=True, help="the one pinned Ollama version to accept")
    parser.add_argument("--ollama-endpoint", default=DEFAULT_ENDPOINT)
    parser.add_argument("--records", type=Path, default=None)
    parser.add_argument("--nightshift-checkout", type=Path, default=None)
    parser.add_argument("--nightshift-config", type=Path, default=None)
    parser.add_argument("--browser-config", type=Path, default=None)
    parser.add_argument("--profile-source", type=Path, default=None)
    parser.add_argument("--hermes-checkout", type=Path, default=None, help="installed Hermes checkout")


def add_jobs_arguments(parser):
    parser.add_argument("--env-file", type=Path, default=None, help=ENV_FILE_HELP)
    parser.add_argument("--brief-file", type=Path, required=True)
    parser.add_argument("--task", required=True, help="short task name used in job ids")
    parser.add_argument("--theme", default="diagnostician pilot")
    parser.add_argument("--approval-reference", required=True, help="captain approval, recorded verbatim")
    parser.add_argument("--ollama-version", required=True, help="the one pinned Ollama version to accept")
    parser.add_argument("--records", type=Path, default=None)
    parser.add_argument(
        "--submit",
        action="store_true",
        help="submit through python3 on PATH (Python 3.11+ required)",
    )
    parser.add_argument("--nightshift-checkout", type=Path, default=None)
    parser.add_argument("--nightshift-config", type=Path, default=None)


def read_env_file(path):
    """Validate the settings file and return its absolute path and settings.

    A regular file (not a link) owned by this user that nobody else can write,
    holding only KEY=VALUE lines for the seven PLAYGROUND_ names. Values are
    literal text: no quotes, no expansion. Comments and blank lines are fine.
    """
    path = Path(os.path.abspath(os.path.expanduser(path)))
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"env file {path} cannot be read: {exc.strerror}") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"env file {path} must be a regular file, not a link")
    if info.st_uid != os.getuid():
        raise ValueError(f"env file {path} must be owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise ValueError(f"env file {path} must not be writable by group or others")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"env file {path} cannot be read as text: {exc}") from None
    settings = {}
    for number, line in enumerate(text.splitlines(), 1):
        where = f"env file {path} line {number}"
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or key not in ENV_KEYS:
            raise ValueError(f"{where}: expected KEY=VALUE with KEY one of {', '.join(ENV_KEYS)}")
        if key in settings:
            raise ValueError(f"{where}: {key} is set twice")
        if not value or any(ord(c) < 32 or ord(c) == 127 or c in "'\"" for c in value):
            raise ValueError(f"{where}: {key} needs a plain value with no quotes or control characters")
        if not value.startswith("/"):
            raise ValueError(f"{where}: {key} must be an absolute path")
        settings[key] = value
    return path, settings


def env_loader(path):
    """Shell text that exports the file's settings without evaluating any of it.

    Each line is checked against the seven known names and exported as the
    literal text it holds. Anything else, comments included, is skipped.
    """
    names = "|".join(f"{key}=*" for key in ENV_KEYS)
    return (
        'while IFS= read -r line || [ -n "$line" ]; do '
        f'case "$line" in {names}) export "$line";; esac; '
        f"done < {shlex.quote(str(path))}"
    )


def resolve_settings(args):
    """Fill unset options from pilot-jobs' file, then the PLAYGROUND_ environment."""
    file_settings = {}
    if args.command == "pilot-jobs" and args.env_file is not None:
        args.env_file, file_settings = read_env_file(args.env_file)
    for option, key in SETTING_OPTIONS.items():
        if not hasattr(args, option) or getattr(args, option) is not None:
            continue
        value = file_settings.get(key) or os.environ.get(key)
        setattr(args, option, Path(value) if value is not None else None)


def _slug(value):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    if not slug or len(slug) > 48:
        raise SystemExit("--task must name the task in 1 to 48 letters, digits or dashes")
    return slug


def _jobs_python():
    """Check that sys.executable is absolute, executable, and reports Python 3.11+."""
    executable = sys.executable
    path = Path(executable)
    if not path.is_absolute():
        raise ValueError("pilot job interpreter must be an absolute path")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("pilot job interpreter must be an executable file")
    try:
        result = subprocess.run(
            [executable, "-c", "import sys; print(sys.version_info[:2])"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot check pilot job interpreter: {exc}") from None
    match = re.fullmatch(r"\((\d+),\s*(\d+)\)", result.stdout.strip())
    if result.returncode != 0 or match is None:
        raise ValueError("pilot job interpreter must run Python and report its version")
    if (int(match.group(1)), int(match.group(2))) < (3, 11):
        raise ValueError("pilot jobs require Python 3.11 or newer for tomllib")
    return executable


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
        lambda profile, args: PrivateGateway(
            HermesRuntime(args.hermes_checkout),
            profile,
            model_endpoint=args.ollama_endpoint,
            lease_seconds=JOB_CAP_MINUTES * 60,
        ),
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

    private, released = None, []

    def stop_private():
        """Reap the arm's gateway once, on whichever path reaches here first, and record the proof."""
        if private is not None and not released:
            memory = None
            try:
                memory = round(private.memory()[1], 1)
            except Exception:  # a missed reading must not block cleanup
                pass
            released.append(private.stop())
            summary["gateway"] = {
                **summary.get("gateway", {}),
                **released[0],
                "code_sha256": private.code_sha256,
                "memory_mib_at_stop": memory,
                **({"evidence": private.evidence} if getattr(private, "evidence", None) else {}),
            }
        return released[0]["released"] if released else True

    def done(reason, **extra):
        stop_private()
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
        private = env.gateway(selected, args)
        gateway = HermesGateway(selected, activity, private.endpoint, private.api_key)

        def gateway_run_ids():
            try:
                events = records.read(attempt_id)["log"]
            except KeyError:  # pre-admission exits have no attempt record or run IDs
                return []
            return [event["data"]["run_id"] for event in events if event["kind"] == "gateway_run"]

        # Before stop() deletes the gateway's folder, its run status and log are copied here.
        private.keep_evidence(
            records.root / "pilot-gateway" / attempt_id,
            gateway_run_ids,
        )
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
                "hermes_code_sha256": private.prepare(),
            },
        )
        tenant = Tenant(env.clock, env.host, env.rules, env.schedule, spec, peak_gib=PEAK_GIB)
        admitted, _ = tenant.prepare([sys.executable, "-m", "playground", "pilot-arm", "--arm", args.arm])
    except Exception as exc:
        reason = getattr(exc, "reason", None)
        extra = {}
        blocking = getattr(exc, "blocking", None)
        if blocking:
            extra["blocking"] = blocking
        return done(
            "not_admitted" if reason else "setup_error",
            error=reason or f"{type(exc).__name__}: {exc}",
            **extra,
        )
    try:
        private.start()  # only an admitted arm gets a gateway
        summary["gateway"] = {"memory_mib_at_start": round(private.memory()[1], 1)}
    except Exception as exc:
        return done("gateway_start_error", error=f"{type(exc).__name__}: {exc}")
    workspace = records.root / "pilot-pages" / attempt_id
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
        gateway.close()  # cancels any owned run first
        stop_private()
    return done("completed", completed=True, **_summary(record))


def render_jobs(args, records):
    """Three jobs for one task: the same cap, estimate and peak; each arm its own seed."""
    python_executable = _jobs_python()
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
    if args.env_file is None:
        prefix = 'cd "$PLAYGROUND_REPO"'
    else:
        prefix = (
            env_loader(args.env_file)
            + ' && cd "${PLAYGROUND_REPO:?PLAYGROUND_REPO is not set in the env file}"'
        )
    jobs = []
    for arm in ARMS:
        seed = f"{task}-{arm}-{secrets.token_hex(8)}"
        argv = [
            python_executable,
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
            "command": ["/bin/zsh", "-lc", prefix + " && exec " + shlex.join(argv)],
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
    resolve_settings(args)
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
                "hermes_checkout",
            ],
        )
        result, path = run_arm(args, env or live_environment(args), records)
        print(json.dumps({**result, "written_to": str(path)}, indent=2, sort_keys=True, default=str))
        return 0 if result["completed"] and result.get("gateway", {}).get("released", True) else 1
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
