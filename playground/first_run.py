"""Daytime check of a pilot arm's first Hermes call, with no model and no change to Pascal.

Starts the arm's private gateway, runs the client's identity preflight and one
Runs API submission against a loopback model stub, stops the gateway, and
proves that nothing reached Pascal's gateway port. It never stops, pauses or
reloads a launchd unit or any gateway it did not start.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .model_stub import ModelStub
from .pascal.activity import Activity, Monitor
from .pascal.builders import select_builder_profile
from .pascal.gateway import HermesGateway
from .pascal.profile import Profile
from .pilot import ARMS, BUILDER, JOB_CAP_MINUTES, PEAK_GIB, resolve_settings
from .private_gateway import PASCAL_PORT, HermesRuntime, PrivateGateway

PROMPT = "First-call check: reply with one short sentence."
RUN_SECONDS = 60
_connections = None
_hooked = False


def _audit(event, args):
    if event == "socket.connect" and _connections is not None:
        _connections.append(args[1])


@contextmanager
def record_connections():
    """Every address this process tries to connect to, including refused attempts."""
    global _connections, _hooked
    if not _hooked:
        sys.addaudithook(_audit)
        _hooked = True
    _connections = seen = []
    try:
        yield seen
    finally:
        _connections = None


def add_arguments(parser):
    parser.add_argument("--arm", required=True, choices=ARMS)
    parser.add_argument("--profile-source", type=Path, default=None)
    parser.add_argument("--hermes-checkout", type=Path, default=None, help="installed Hermes checkout")


def _remove(path):
    for entry in (path, *path.rglob("*")):
        if entry.is_dir() and not entry.is_symlink():
            entry.chmod(0o700)  # a staged profile is read-only
    shutil.rmtree(path, ignore_errors=True)


def check(args):
    """Run the check. Returns (passed, report lines)."""
    stage, failure, peak, idle, run_id, code_sha = "setup", None, 0.0, None, None, None
    stub, private, client, monitor, scratch = ModelStub(), None, None, None, None
    with record_connections() as connections:
        try:
            scratch = Path(tempfile.mkdtemp(prefix="pg-first-")).resolve()
            selected = select_builder_profile(
                Profile(args.profile_source).stage(scratch / "profile"), BUILDER
            )
            private = PrivateGateway(
                HermesRuntime(args.hermes_checkout),
                selected,
                model_endpoint=stub.endpoint,
                lease_seconds=JOB_CAP_MINUTES * 60,
            )
            code_sha = private.prepare()
            stage = "private gateway start"
            private.start()
            idle = private.memory()
            activity = Activity()
            monitor = Monitor(
                activity, read_idle=lambda: 3600.0
            )  # a daytime check: no captain input to wait out
            monitor.start()
            client = HermesGateway(selected, activity, private.endpoint, private.api_key)
            stage = "client preflight (capabilities, toolsets, skills)"
            client.identity()
            stage = "run submission"
            client.begin(f"first-call-{args.arm}", PROMPT, 64, time.monotonic() + RUN_SECONDS)
            stage = "run result"
            reply = None
            while reply is None:
                peak = max(peak, private.memory()[1])
                reply = client.poll(f"first-call-{args.arm}")
                time.sleep(0.05)
            run_id = client.pending[f"first-call-{args.arm}"].run_id
            if not run_id or ("POST", "/v1/chat/completions") not in stub.requests:
                raise RuntimeError("the run did not reach the model stub with an owned run id")
            peak = max(peak, private.memory()[1])
        except Exception as exc:
            failure = f"{stage}: {exc}"
        finally:
            if client is not None and not client.close():
                failure = failure or "cleanup: an owned run was not proven released"
            if monitor is not None:
                monitor.close()
            release = private.stop() if private is not None else {"released": True}
            stub.close()
            if scratch is not None:
                _remove(scratch)
    ports = sorted({address[1] for address in connections if isinstance(address, tuple)})
    if PASCAL_PORT in ports:
        failure = failure or f"port {PASCAL_PORT} was contacted"
    state = (
        "gateway stopped, port closed, no process left"
        if release["released"]
        else f"GATEWAY NOT PROVEN STOPPED: {release}"
    )
    if not release["released"]:
        failure = failure or "cleanup: the private gateway was not proven stopped"
    cap = PEAK_GIB * 1024
    lines = []
    if failure:
        lines.append(f"FAIL {args.arm}: {failure}; {state}")
    else:
        lines.append(
            f"PASS {args.arm}: private Runs API accepted one run ({run_id}) and finished against the model stub; "
            f"port {PASCAL_PORT} never contacted (client connected only to port(s) {ports}); {state}"
        )
    if idle:
        lines.append(
            f"memory: gateway process tree {idle[0]} processes, {idle[1]:.0f} MiB idle, {peak:.0f} MiB peak "
            f"during the run; admission cap {cap} MiB ({PEAK_GIB} GiB) for the builder model alone"
        )
    if code_sha:
        lines.append(f"hermes code copy: sha256 {code_sha}")
    return failure is None, lines


def main(args):
    resolve_settings(args)
    for name in ("profile_source", "hermes_checkout"):
        if not getattr(args, name):
            raise SystemExit(f"--{name.replace('_', '-')} (or its PLAYGROUND_ variable) is required")
    passed, lines = check(args)
    print("\n".join(lines))
    return 0 if passed else 1
