"""Independent local browser checks. Importing this module launches nothing."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

from ..pascal.profile import plain_path
from ..gates import warning_reading_allowed
from ..shelf import Shelf

SCRIPT = Path(__file__).with_name("run.mjs")


def runner_evidence(record):
    """Reconcile independent supervisor samples, event times, counts and caps."""
    import math
    from datetime import datetime

    failures = []
    try:
        resources, log = record["resources"], record["log"]
        limits, trace = resources["limits"], resources["trace"]
        if not trace:
            raise ValueError("missing memory and power samples")
        numbers = list(limits.values()) + [
            resources[k]
            for k in ("requests", "tool_calls", "elapsed_seconds", "peak_tool_gib", "peak_own_gib")
        ]
        if any(not math.isfinite(n) or n < 0 for n in numbers):
            raise ValueError("nonfinite limit evidence")
        if resources["requests"] > limits["requests"] or resources["tool_calls"] > limits["tool_calls"]:
            failures.append("request/tool count")
        if resources["elapsed_seconds"] >= limits["elapsed_seconds"]:
            failures.append("attempt deadline")
        if trace[0]["free_gib"] < 14 or trace[0]["awake_seconds"] < limits["elapsed_seconds"]:
            failures.append("admission headroom/awake budget")
        builder_request_id = None
        builder_request_at = builder_reply_at = None
        for event in log:
            kind, data = event["kind"], event["data"]
            if kind == "request" and data.get("role", "builder") == "builder" and builder_request_id is None:
                builder_request_id = data["id"]
                builder_request_at = data.get("observed_at")
            elif kind == "reply" and data.get("request_id") == builder_request_id and builder_reply_at is None:
                builder_reply_at = data.get("observed_at")
        for i, reading in enumerate(trace):
            if any(
                not math.isfinite(reading[k]) or reading[k] < 0
                for k in ("at", "free_gib", "swap_gib", "tool_gib", "own_gib", "awake_seconds")
            ):
                failures.append("invalid memory sample")
            if (
                (
                    reading["pressure"] != "normal"
                    and not (
                        reading["pressure"] == "warning"
                        and warning_reading_allowed(
                            reading,
                            builder_request_at,
                            builder_reply_at,
                            loading=builder_reply_at is not None,
                        )
                    )
                )
                or not reading["mains"]
                or reading["free_gib"] < 4
                or reading["own_gib"] > 10
                or reading["tool_gib"] > limits["tool_gib"]
            ):
                failures.append("memory/power envelope")
            for previous in trace[:i]:
                if (
                    reading["at"] >= previous["at"]
                    and 0 <= reading["at"] - previous["at"] <= 30
                    and reading["swap_gib"] - previous["swap_gib"] >= 0.5
                ):
                    failures.append("swap growth")
        pending = {}
        roles = {}
        tool_started = None
        requests = tools = 0
        for event in log:
            kind, data = event["kind"], event["data"]
            timestamp = datetime.fromisoformat(event["time"]["utc"]) if "time" in event else None
            if kind == "request":
                requests += 1
                role = data.get("role", "builder")
                pending[data["id"]] = (timestamp, role)
                roles[data["id"]] = role
            elif kind == "reply":
                role = roles.get(data["request_id"], "builder")
                request = pending.pop(data["request_id"], None)
                if role == "reviewer":
                    continue
                start, _ = request if request else (None, role)
                if (
                    start is None
                    or timestamp is None
                    or not 0 <= (timestamp - start).total_seconds() < limits["request_seconds"]
                    or data["cut_off"]
                    or not 0 <= data["tokens"] <= limits["reply_tokens"]
                ):
                    failures.append("reply/deadline/cutoff")
            elif kind == "request_released":
                if data.get("request_ack") is True:
                    pending.pop(data["request_id"], None)
            elif kind == "tool":
                tools += 1
                tool_started = timestamp
            elif kind == "tool_result":
                if (
                    tool_started is None
                    or timestamp is None
                    or not 0 <= (timestamp - tool_started).total_seconds() < limits["tool_seconds"]
                ):
                    failures.append("tool deadline")
                tool_started = None
        if (
            pending
            or tool_started is not None
            or requests != resources["requests"]
            or tools != resources["tool_calls"]
        ):
            failures.append("missing request/tool completion evidence")
        if (record.get("outcome") or {}).get("resource_abort"):
            failures.append("runner resource abort")
        return {
            "passed": not failures,
            "limits": limits,
            "traceSamples": len(trace),
            "failures": sorted(set(failures)),
        }
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return {"passed": False, "reason": "missing or invalid supervisor evidence: " + str(exc)}


def bundle_hash(root):
    root = plain_path(root)
    files = {}
    for p in sorted(root.rglob("*")):
        plain_path(p)
        if p.is_file():
            if p.relative_to(root).parts[0] == "shelf":
                raise ValueError("reserved shelf path")
            if p.suffix not in (".html", ".css", ".js", ".json"):
                raise ValueError("only original HTML, CSS, JS and JSON are page inputs")
            if p.stat().st_size > 1024 * 1024:
                raise ValueError("page file exceeds checker snapshot cap")
            files[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    if len(files) > 64:
        raise ValueError("too many page inputs")
    return files


class BrowserChecker:
    """A supervisor-owned service. No browser/checker tool is given to Pascal.

    Each call creates a private immutable snapshot and a fresh browser process.
    setup() is mandatory before the runner reserves an attempt. check() repeats
    browser/WebGL readiness before loading the candidate snapshot.
    """

    version = "p3-deterministic-v1"

    def __init__(self, *, host, bundle, records, attempt_id, rung, shelf=None, parent=None):
        self.host = dict(host)
        self.bundle = plain_path(bundle)
        self.records = records
        self.attempt_id = attempt_id
        self.rung = rung
        self.shelf = shelf or Shelf()
        self.parent = parent
        self.round = 0
        self.ready = False
        self.readiness_result = None
        self.last_result = None
        self.process = None
        self.emit = None
        self.pulse = None
        self.output = None

    def _destination(self):
        self.round += 1
        # Hash the identifier: a model-provided attempt name cannot select a path.
        name = hashlib.sha256(self.attempt_id.encode()).hexdigest()
        root = plain_path(self.records.root / "browser" / name)
        if root.is_relative_to(self.bundle) or self.shelf.root.is_relative_to(root):
            raise ValueError("checker records must be outside writable attempts and shelf")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if stat.S_IMODE(root.stat().st_mode) & 0o077:
            raise ValueError("browser records must be private")
        for n in range(self.round, self.round + 10000):
            out = root / f"round-{n:04d}"
            try:
                out.mkdir(mode=0o700)
                self.round = n
                return out
            except FileExistsError:
                continue
        raise ValueError("browser record round space exhausted")

    def _run(self, *, preflight=False, cut_off=False, calibration_timeout=False, calibration_rule=None):
        self.shelf.verify()
        out = self._destination()
        self.output = out
        request = {
            "host": self.host,
            "shelf": str(self.shelf.root),
            "output": str(out),
            "rung": self.rung,
            "attemptId": self.attempt_id,
            "parentAttempt": self.parent,
            "preflightOnly": preflight,
            "cutOff": cut_off,
            "calibrationTimeout": calibration_timeout,
            "calibrationRule": calibration_rule,
        }
        if not preflight:
            from shutil import copyfile

            try:
                before = bundle_hash(self.bundle)
            except ValueError as exc:
                return self._reject_bundle(out, "C3.unapproved_bundle", str(exc))
            snapshot = out / "bundle"
            snapshot.mkdir(mode=0o700)
            for name in before:
                target = snapshot / name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                copyfile(plain_path(self.bundle / name), target)
            if bundle_hash(snapshot) != before or bundle_hash(self.bundle) != before:
                return self._reject_bundle(out, "C4.unstable_bundle", "bundle changed while snapshotting")
            record = self.records.read(self.attempt_id)
            request.update(bundle=str(snapshot), runnerEvidence=runner_evidence(record))
            if self.rung == 3:
                try:
                    parent = self.records.read(self.parent) if self.parent else None
                except KeyError:
                    parent = None
                expected = parent["checker"].get("bundle_files", {}) if parent else {}
                certified = False
                if parent:
                    try:
                        certificate = Path(parent["checker"]["private_round"])
                        certified = (
                            hashlib.sha256(certificate.read_bytes()).hexdigest()
                            == parent["checker"]["round_sha256"]
                        )
                        certified = certified and json.loads(certificate.read_text())["status"] == "passed"
                    except (KeyError, OSError, TypeError, ValueError):
                        certified = False
                retained = all(before.get("parent/" + name) == h for name, h in expected.items())
                request["parentEvidence"] = {
                    "passed": bool(
                        parent
                        and parent["identity"]["rung"] == 2
                        and parent["outcome"]["status"] == "passed"
                        and parent["checker"]["version"] == self.version
                        and record["identity"]["parent_attempt"] == self.parent
                        and certified
                        and expected
                        and retained
                        and parent["checker"].get("bundle_sha256")
                        == record["brief_and_inputs"].get("parent_bundle_hash")
                    ),
                    "parentAttempt": self.parent,
                    "certificateVerified": certified,
                    "retainedVerified": retained,
                    "retainedFiles": expected,
                }
        request_file = out / "request.json"
        request_file.write_text(json.dumps(request))
        request_file.chmod(0o600)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(out),
            "TMPDIR": str(out),
            "LANG": "en_US.UTF-8",
        }
        # No credentials or user's browser profile is inherited. The browser
        # child belongs to the attempt's process tree, not a user's Chrome.
        with (out / "driver.log").open("xb") as log:
            try:
                self.process = subprocess.Popen(
                    [self.host["node"], str(SCRIPT), str(request_file)],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
                if self.emit is not None:
                    self.emit("checker_started", {"ownership_path": str(out / "owned-browser.json")})
                import time

                deadline = time.monotonic() + 190
                while self.process.poll() is None:
                    if self.pulse is not None:
                        self.pulse()
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(self.process.args, 190)
                    time.sleep(0.1)
            except subprocess.TimeoutExpired:
                self.cancel()
            except (OSError, KeyError) as exc:
                (out / "results.json").write_text(
                    json.dumps(
                        {
                            "status": "setup_failure",
                            "checks": {},
                            "screenshots": [],
                            "findings": ["setup.browser_host_unavailable"],
                            "diagnostic": str(exc),
                        }
                    )
                )
            except BaseException as exc:
                self.cancel()
                interrupted = out / "results.json"
                data = (
                    json.loads(interrupted.read_text())
                    if interrupted.exists()
                    else {"checks": {}, "screenshots": []}
                )
                data.update(status="interrupted", interruption=str(exc), completed=True)
                interrupted.write_text(json.dumps(data, indent=2))
                interrupted.chmod(0o600)
                raise
        result_file = out / "results.json"
        if not result_file.exists():
            result_file.write_text(
                json.dumps(
                    {
                        "status": "setup_failure",
                        "checks": {},
                        "screenshots": [],
                        "findings": ["setup.driver_crash"],
                    }
                )
            )
        self.last_result = json.loads(result_file.read_text())
        if not self.last_result.get("completed") and self.last_result.get("findings") != [
            "setup.browser_host_unavailable"
        ]:
            self.last_result.update(status="setup_failure", findings=["setup.driver_crash"])
            result_file.write_text(json.dumps(self.last_result, indent=2))
        result_file.chmod(0o600)
        self.last_result["record"] = str(result_file)
        return self.last_result

    def _reject_bundle(self, out, finding, diagnostic):
        from shutil import copyfile

        screenshots = []
        if self.readiness_result:
            original = Path(self.readiness_result["record"]).parent
            for picture in self.readiness_result.get("screenshots", [])[:1]:
                target = out / "readiness.png"
                copyfile(original / picture["path"], target)
                target.chmod(0o600)
                screenshots.append(dict(picture, path=target.name))
        result = {
            "schema": 1,
            "checker": self.version,
            "seed": 42,
            "rung": self.rung,
            "attemptId": self.attempt_id,
            "status": "failed",
            "completed": True,
            "checks": {"C1": {"passed": self.ready}, "bundle": {"passed": False}},
            "findings": [finding],
            "diagnostic": diagnostic,
            "screenshots": screenshots,
            "browser_reaped": True,
            "page_loaded": False,
        }
        file = out / "results.json"
        file.write_text(json.dumps(result, indent=2) + "\n")
        file.chmod(0o600)
        self.last_result = dict(result, record=str(file))
        return self.last_result

    def setup(self):
        self.readiness_result = self._run(preflight=True)
        self.ready = self.readiness_result["status"] == "ready"
        return self.ready

    def check(self):
        if not self.ready:
            raise RuntimeError("browser/WebGL preflight has not passed before attempt")
        record = self.records.read(self.attempt_id)
        roles = {
            event["data"]["id"]: event["data"].get("role", "builder")
            for event in record["log"]
            if event["kind"] == "request"
        }
        cut_off = any(
            event["kind"] == "reply"
            and event["data"].get("cut_off")
            and roles.get(event["data"]["request_id"], "builder") != "reviewer"
            for event in record["log"]
        )
        result = self._run(cut_off=cut_off)
        if result["status"] == "setup_failure":
            raise RuntimeError("browser setup failure: " + ", ".join(result["findings"]))
        return {
            **{k: v["passed"] for k, v in result["checks"].items()},
            "checker_complete": result["status"] == "passed",
        }

    def calibrate(self, *, rule=None, cut_off=False, timeout=False):
        """Measure a calibration fixture; never issue an attempt verdict."""
        if not self.ready:
            raise RuntimeError("calibration requires known-good readiness")
        return self._run(calibration_rule=rule, cut_off=cut_off, calibration_timeout=timeout)

    def details(self):
        """Measured evidence per check from the last round, for the P4R stuck rule."""
        result = self.last_result or {}
        details = dict(result.get("checks", {}))
        for name, check in details.items():
            if isinstance(check, dict) and check.get("passed") is False:
                details[name] = {
                    **check,
                    "errors": result.get("errors", []),
                    "diagnostic": result.get("diagnostic"),
                }
        if result.get("status") != "passed" and not any(
            not check.get("passed") for check in details.values()
        ):
            details["checker.execution_complete"] = result.get("diagnostic")
        return details

    def bind_emit(self, emit):
        self.emit = emit

    def bind_guard(self, pulse):
        self.pulse = pulse

    def summary(self):
        from ..contracts import digest

        result = self.last_result or {}
        files = {p.removeprefix("/"): h for p, h in result.get("bundle", {}).items()}
        private_round = result.get("record")
        return {
            "private_round": private_round,
            "round_sha256": hashlib.sha256(Path(private_round).read_bytes()).hexdigest()
            if private_round
            else None,
            "bundle_files": files,
            "bundle_sha256": digest(files),
            "findings": result.get("findings", []),
            "screenshots": result.get("screenshots", []),
        }

    def cancel(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1)
        return cleanup_browser(self.output / "owned-browser.json") if self.output else True


def cleanup_browser(receipt):
    """Kill only the browser group identified by a private receipt and token."""
    import signal
    import time

    receipt = Path(receipt)
    try:
        receipt.with_suffix(".stop").touch(mode=0o600, exist_ok=True)
        if not receipt.exists():
            return True  # The guardian refuses exec after its controller is gone.
        data = json.loads(receipt.read_text())
        pid, token = data["pid"], data["token"]
        if type(pid) is not int or pid <= 0 or not isinstance(token, str) or len(token) != 64:
            return False
        command = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=1
        ).stdout
        if not command:
            return True
        if "--playground-owner-token=" + token not in command or os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return False
    until = time.monotonic() + 1
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False
