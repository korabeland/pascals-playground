"""One attempt, with a separate process supervisor and durable finalization."""

from __future__ import annotations

import multiprocessing
import os
import signal
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

from .contracts import Checker, Clock, Gateway, Host, Request, Reviewer, Spec, Tool, Tools
from .gates import CLEANUP_SECONDS, EASTERN, Guard, Lease, SAMPLE_SECONDS, Stop
from .records import Records
from .pascal.gateway import HermesGateway, HermesRunFailed
from .transport import HermesControl, OwnedControl, policy


@dataclass
class Services:
    clock: Clock
    host: Host
    gateway: Gateway
    tools: Tools
    checker: Checker
    activity_monitor: object = None
    reviewer: Reviewer | None = None  # P4R: a fresh, separate reviewer conversation.
    swap: object = None  # Pilot full arm: one local model loaded at a time.

    @classmethod
    def staged_pascal(cls, clock, integration, tools, checker):
        """Bind one staged Pascal gateway to its shared host and parent monitor."""
        return cls(clock, integration.host, integration.gateway, tools, checker, integration.monitor)


class Attempt:
    def __init__(self, spec, records, services, emit, *, builder_load_eligible):
        self.spec, self.records, self.services, self.emit = spec, records, services, emit
        self.builder_load_eligible = builder_load_eligible
        self.pilot_live = False
        self.lease = Lease()
        self.guard = Guard(
            spec, services.clock, services.host, services.gateway, emit, self.lease, services.reviewer
        )
        self.active_request = None
        self.review_mode = None
        self.active_gateway = services.gateway
        self.active_tool = False
        self.requests = self.tool_calls = 0
        self.role_requests = {"builder": 0, "reviewer": 0}
        self.seen = set()
        self.issued_requests = set()

    def cancel(self):
        clock, gateway, tools = self.services.clock, self.active_gateway, self.services.tools
        started = self.lease.signal_at if self.lease.signal_at is not None else clock.monotonic()
        origin_known = self.lease.reason != "captain_activity" or self.lease.signal_at is not None
        request_done = self.active_request is None
        tool_done = not self.active_tool
        while True:
            if not request_done:
                request_done = gateway.cancel(self.active_request)
            if not tool_done:
                tool_done = tools.cancel()
            elapsed = clock.monotonic() - started
            if request_done and tool_done or elapsed >= 2:
                target_met = request_done and tool_done and elapsed <= 2 and origin_known
                self.emit(
                    "cancellation",
                    {
                        "request_id": self.active_request,
                        "request_ack": request_done,
                        "tool_ack": tool_done,
                        "seconds": elapsed,
                        "signal_at": self.lease.signal_at,
                        "signal_time_known": origin_known,
                        "target_met": target_met,
                    },
                )
                return target_met
            clock.sleep(min(SAMPLE_SECONDS, 2 - elapsed))

    def release_request(self):
        """Cancel and forget the active request after a soft reviewer problem."""
        clock, request_id = self.services.clock, self.active_request
        if request_id is None:
            return
        started = clock.monotonic()
        while not self.active_gateway.cancel(request_id):
            if clock.monotonic() - started >= 2:
                raise Stop("reviewer_cancel_unproven")
            clock.sleep(SAMPLE_SECONDS)
        self.emit("request_released", {"request_id": request_id, "request_ack": True})
        self.active_request = None

    def wait(self, poll, deadline, reason):
        clock = self.services.clock

        def stop_for_deadline():
            if reason == "request_timeout" and self.active_request is not None and isinstance(
                self.active_gateway, HermesGateway
            ):
                evidence = self.active_gateway.request_timeout_evidence(self.active_request)
                if evidence is not None:
                    self.emit("error", evidence)
            raise Stop(reason)

        def check_guard():
            try:
                self.guard.check()
            except (OSError, TimeoutError):
                if (
                    reason == "request_timeout"
                    and self.active_request is not None
                    and isinstance(self.active_gateway, HermesGateway)
                    and clock.monotonic() >= deadline
                    and self.active_gateway.request_timeout_evidence(self.active_request) is not None
                ):
                    stop_for_deadline()
                raise

        while True:
            if clock.monotonic() >= deadline:
                stop_for_deadline()
            check_guard()
            if clock.monotonic() >= deadline:
                stop_for_deadline()
            value = poll()
            if clock.monotonic() >= deadline:
                stop_for_deadline()
            # Check again after a reply; an instant reply never outruns priority.
            check_guard()
            if value is not None:
                return value
            clock.sleep(SAMPLE_SECONDS)

    def request(self, action, *, role="builder", images=(), cap=None):
        """One owned model request. Review roles draw on separate allowances."""
        spec = self.spec
        service = self.services.reviewer if role == "reviewer" else self.services.gateway
        self.guard.check(request=True)
        if self.requests >= spec.limits.requests:
            raise Stop("request_limit")
        if spec.review is not None:
            allowance = getattr(spec.review, role + "_requests")
            if self.role_requests[role] >= allowance:
                raise Stop(role + "_request_limit")
        cap = spec.limits.reply_tokens if cap is None else cap
        if cap < 1:
            raise Stop("context_exhausted")
        if role == "builder" and spec.review is not None and spec.review.repair_rounds is not None:
            swap = self.services.swap
            if swap is None:
                raise Stop("reviewer_residency_unproven", "setup_failure")
            started = self.services.clock.monotonic()
            budget = spec.limits.elapsed_seconds - CLEANUP_SECONDS - (started - self.guard.started)
            if budget <= 0:
                raise Stop("elapsed_limit")
            try:
                evidence = swap.ensure_reviewer_absent(budget)
            except Stop:
                self.emit(
                    "reviewer_residency",
                    {
                        "confirmed": False,
                        "reviewer_unload_seconds": self.services.clock.monotonic() - started,
                    },
                )
                raise
            except Exception as exc:
                self.emit(
                    "reviewer_residency",
                    {
                        "confirmed": False,
                        "reviewer_unload_seconds": self.services.clock.monotonic() - started,
                    },
                )
                raise Stop("reviewer_residency_unproven", "setup_failure") from exc
            self.emit("reviewer_residency", {"confirmed": True, **evidence})
            self.guard.check(request=True)
        self.records.reserve_request(spec, self.services.clock.now(), action.prompt, role)
        request_id = f"{spec.attempt_id}:{self.requests + 1}"
        self.issued_requests.add(request_id)
        self.active_request = request_id
        self.active_gateway = service
        self.requests += 1
        self.role_requests[role] += 1
        deadline = self.services.clock.monotonic() + spec.limits.request_seconds
        self.emit(
            "request",
            {
                "id": request_id,
                "prompt": action.prompt,
                "cap": cap,
                "deadline": deadline,
                **({"role": role} if spec.review is not None else {}),
                **({"images": list(images)} if images else {}),
            },
        )
        begin = (
            (lambda: service.begin(request_id, action.prompt, cap, deadline, images))
            if role == "reviewer"
            else (lambda: service.begin(request_id, action.prompt, cap, deadline))
        )
        if isinstance(service, HermesGateway):
            service.run_id_callback = lambda rid, run_id: self.emit(
                "gateway_run", {"request_id": rid, "run_id": run_id}
            )
        if self.pilot_live and role == "builder" and self.builder_load_eligible:
            self.guard.allow_swap_growth = True
            self.builder_load_eligible = False
        self.lease.admit(begin, lambda: service.cancel(request_id))

        def poll():
            reply = service.poll(request_id)
            if reply is not None and reply.request_id in self.issued_requests:
                data = {
                    "request_id": reply.request_id,
                    "text": reply.text,
                    "tokens": reply.tokens,
                    "cut_off": reply.cut_off,
                }
                if getattr(reply, "problem", None) is not None:
                    data["problem"] = reply.problem
                if getattr(reply, "transport_complete", False):
                    data["transport_complete"] = True
                self.guard.allow_swap_growth = False
                self.builder_load_eligible = False
                self.emit("reply", data)
            return reply

        reply = self.wait(poll, deadline, "request_timeout")
        if reply.request_id != request_id or reply.request_id in self.seen:
            raise Stop("duplicate_or_foreign_reply")
        self.seen.add(reply.request_id)
        if getattr(reply, "problem", None):
            raise Stop(reply.problem)
        if reply.cut_off:
            raise Stop("cut_off")
        if type(reply.tokens) is not int or reply.tokens < 0:
            raise Stop("invalid_reply")
        if reply.tokens > cap:
            raise Stop("reply_limit")
        self.active_request = None
        return reply

    def tool(self, action):
        self.guard.check()
        if self.tool_calls >= self.spec.limits.tool_calls:
            raise Stop("tool_limit")
        self.active_tool = True
        self.tool_calls += 1
        deadline = self.services.clock.monotonic() + self.spec.limits.tool_seconds
        self.emit("tool", vars(action))

        def start():
            handle = self.services.tools.begin(action)
            if handle:
                self.emit("tool_started", handle)

        self.lease.admit(start, self.services.tools.cancel)
        result = self.wait(self.services.tools.poll, deadline, "tool_timeout")
        self.emit("tool_result", result)
        self.active_tool = False
        return result

    def check_page(self, **extra):
        """Run the independent checker once and record its verdict durably."""
        services = self.services
        try:
            checks = services.checker.check()
        except Stop:
            raise
        except Exception as exc:
            self.emit("error", {"type": type(exc).__name__, "message": str(exc)})
            raise Stop("checker_error", "setup_failure") from exc
        self.guard.check()
        if not checks or any(type(v) is not bool for v in checks.values()):
            raise Stop("checker_invalid", "setup_failure")
        self.emit(
            "checker",
            {
                "version": services.checker.version,
                "setup": "passed",
                "checks": checks,
                "verdict": "passed" if all(checks.values()) else "failed",
                **(services.checker.summary() if hasattr(services.checker, "summary") else {}),
                **extra,
            },
        )
        return checks

    def run(self, actions):
        spec, services = self.spec, self.services
        outcome, reason = "failed", "worker_crash"
        try:
            transport_policy = policy(services, spec)
            self.pilot_live = transport_policy["mode"] == "pilot-night-live"
            self.guard.allow_warning_pressure = self.pilot_live
            self.guard.allow_swap_growth = False
            if hasattr(services.checker, "bind_emit"):
                services.checker.bind_emit(self.emit)
            if hasattr(services.checker, "bind_guard"):
                services.checker.bind_guard(self.guard.check)
            self.guard.approval()
            self.guard.check(admission=True)
            try:
                setup = services.tools.setup() and services.checker.setup()
            except Stop:
                raise
            except Exception as exc:
                self.emit("error", {"type": type(exc).__name__, "message": str(exc)})
                raise Stop("setup_failed", "setup_failure") from exc
            self.emit(
                "checker",
                {
                    "version": services.checker.version,
                    "setup": "passed" if setup else "failed",
                    "checks": {},
                    "verdict": "not_run",
                },
            )
            if not setup:
                raise Stop("setup_failed", "setup_failure")
            # Setup may take time or change host state; approval and admission
            # are rechecked immediately before spending the one-run reservation.
            self.guard.approval()
            self.guard.check(admission=True)
            review_mode = self.records.reserve(
                spec,
                services.clock.now(),
                checker_version=getattr(services.checker, "version", None),
                transport_mode=transport_policy["mode"],
            )
            self.review_mode = review_mode
            self.emit(
                "network_policy",
                {
                    **transport_policy,
                    "build": "file operations only; adapter policy evidence in tool_started; fakes do no host I/O",
                    "research": "not provided in P1",
                },
            )
            if spec.review is not None:
                # The P4R loop owns rounds and per-round checks. It returns only
                # through checker pass, a hard limit or the stuck rule.
                if not hasattr(actions, "drive"):
                    raise Stop("review_driver_required", "setup_failure")
                outcome, reason = actions.drive(self)
            elif getattr(actions, "builder_only", False):
                if policy(services, spec)["mode"] != "hermes-night-live":
                    raise Stop("builder_only_live_required", "setup_failure")
                outcome, reason = actions.drive(self)
            else:
                if hasattr(actions, "drive"):
                    raise Stop("review_config_required", "setup_failure")
                for action in actions:
                    if isinstance(action, Request):
                        self.request(action)
                    elif isinstance(action, Tool):
                        self.tool(action)
                    else:
                        raise Stop("unknown_action", "setup_failure")
                self.guard.check(request=True)
                passed = all(self.check_page().values())
                outcome, reason = (
                    ("passed", "code_checks_passed") if passed else ("failed", "code_check_failed")
                )
        except Stop as stop:
            outcome, reason = stop.outcome, stop.reason
        except Exception as exc:
            # `evidence` (a Hermes run failure's underlying exception and error text) is extra detail only.
            self.emit(
                "error",
                {
                    "type": type(exc).__name__,
                    "message": str(exc),
                    **(exc.evidence if isinstance(exc, HermesRunFailed) else {}),
                },
            )
            outcome, reason = "failed", "worker_error"
        finally:
            # Cleanup belongs inside the attempt deadline. Closing is sticky.
            if outcome == "passed":
                try:
                    self.guard.check(request=True)
                except Stop as stop:
                    outcome, reason = stop.outcome, stop.reason
            self.lease.reason = self.lease.reason or reason
            if services.activity_monitor is not None:
                signal_at = self.lease.signal_at
                signal_time_known = self.lease.reason != "captain_activity" or signal_at is not None
                self.emit(
                    "cleanup_started",
                    {
                        "at": signal_at if signal_at is not None else services.clock.monotonic(),
                        "signal_time_known": signal_time_known,
                        "source_time_os_monotonic": self.lease.reason == "captain_activity"
                        and signal_at is not None,
                    },
                )
            if not self.cancel():
                self.emit(
                    "error",
                    {"message": "cancellation target unproven; daytime live inference remains disabled"},
                )
            elapsed = services.clock.monotonic() - self.guard.started
            self.emit("elapsed", elapsed)
            if elapsed >= spec.limits.elapsed_seconds:
                outcome, reason = "failed", "elapsed_limit"
        return outcome, reason


def _worker(
    connection,
    inherited_lock,
    inherited_parent,
    supervisor_pid,
    spec,
    records,
    services,
    actions,
    builder_load_eligible,
):
    # The worker must not retain the supervisor's recovery lock after a crash.
    os.close(inherited_lock)
    os.close(inherited_parent)
    os.setsid()
    connection.send(("ready", None))
    connection.recv()  # Parent now owns this exact process group, before any work.
    started = services.clock.monotonic()
    orphan_stop = threading.Event()
    event_lock = threading.Lock()

    def watch_supervisor():
        while not orphan_stop.wait(0.05):
            if os.getppid() != supervisor_pid:
                try:
                    os.killpg(os.getpid(), signal.SIGKILL)
                except ProcessLookupError:
                    os.kill(os.getpid(), signal.SIGKILL)
                return

    if services.activity_monitor is not None:
        threading.Thread(target=watch_supervisor, daemon=True).start()

    def emit(kind, data):
        with event_lock:
            connection.send(
                ("event", (kind, data, services.clock.now(), services.clock.monotonic() - started))
            )
            connection.recv()  # Durable commit precedes the associated service action.

    try:
        outcome, reason = Attempt(
            spec, records, services, emit, builder_load_eligible=builder_load_eligible
        ).run(actions)
        connection.send(("terminal", (outcome, reason, services.clock.now())))
    finally:
        if services.activity_monitor is not None and os.getppid() != supervisor_pid:
            try:
                os.killpg(os.getpid(), signal.SIGKILL)
            except ProcessLookupError:
                os.kill(os.getpid(), signal.SIGKILL)
        orphan_stop.set()
        connection.close()


def _kill_owned_group(process, ready):
    if ready:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # macOS can return EPERM for an exited, unreaped group leader.
            # Fall back to the owned child handle, then reap and verify exit.
            try:
                process.kill()
            except (ProcessLookupError, PermissionError):
                pass
    elif process.is_alive():
        process.kill()
    process.join(timeout=2)
    if process.is_alive():
        raise RuntimeError("owned worker did not exit after cancellation")


class OllamaControl:
    """Parent-side accounting for synchronous reviewer requests in the worker."""

    def __init__(self):
        self.pending = set()
        self.completed = set()

    def register(self, request_id):
        self.pending.add(request_id)

    def completed_response(self, request_id, reply):
        if reply.get("transport_complete") is True:
            self.completed.add(request_id)

    def cancel(self):
        # The supervisor closes the request by killing the owned process group.
        return None

    def finish(self, *, local_complete, started, signal_known=True, released=None):
        evidence = self.completed if released is None else released
        upstream = local_complete and self.pending <= evidence
        elapsed = time.monotonic() - started
        return {
            "request_ids": sorted(self.pending),
            "local_complete": local_complete,
            "upstream_released": upstream,
            "server_release_evidence": (
                "confirmed reviewer unload"
                if released is not None and upstream
                else "complete HTTP response"
                if upstream
                else "not proven by client disconnect"
            ),
            "seconds": elapsed,
            "signal_time_known": signal_known,
            "target_met": local_complete and upstream and signal_known and elapsed <= 2,
        }


class PilotControl:
    """Parent controls for a pilot attempt: Hermes builder runs and Ollama reviewer requests."""

    def __init__(self, gateway):
        self.hermes = HermesControl(gateway)
        self.reviewer = OllamaControl()
        self.pending_reviewer_swaps = []
        self.reviewer_unloaded = set()

    def register(self, request_id, role="builder"):
        (self.reviewer if role == "reviewer" else self.hermes).register(request_id)
        if role == "reviewer":
            self.pending_reviewer_swaps.append(request_id)

    def review_swap(self, entry):
        if self.pending_reviewer_swaps and entry.get("reviewer_unload_seconds") is not None:
            request_id = self.pending_reviewer_swaps.pop(0)
            self.reviewer_unloaded.add(request_id)

    def register_run(self, request_id, run_id):
        self.hermes.register_run(request_id, run_id)

    def completed(self, request_id, reply):
        self.hermes.completed(request_id)
        self.reviewer.completed_response(request_id, reply)

    def cancel(self):
        self.hermes.cancel()

    def finish(self, *, local_complete, started, signal_known=True):
        builder = self.hermes.finish(
            local_complete=local_complete, started=started, signal_known=signal_known
        )
        reviewer = self.reviewer.finish(
            local_complete=local_complete,
            started=started,
            signal_known=signal_known,
            released=self.reviewer_unloaded,
        )
        return {
            "request_ids": sorted(set(builder["request_ids"]) | set(reviewer["request_ids"])),
            "run_ids": builder["run_ids"],
            "unknown_request_ids": builder["unknown_request_ids"],
            "local_complete": local_complete,
            "upstream_released": builder["upstream_released"] and reviewer["upstream_released"],
            "builder": builder,
            "reviewer": reviewer,
            "seconds": max(builder["seconds"], reviewer["seconds"]),
            "signal_time_known": signal_known,
            "target_met": builder["target_met"] and reviewer["target_met"],
        }


class ParentSampler:
    """Host readings refreshed by a parent thread, for the pilot's parent guard.

    The live tenant's priority reading runs Nightshift's occupancy and
    admission readers, which take longer than the supervisor's 0.1 second
    observation bound. The thread keeps the newest priority and memory
    readings; each keeps its own timestamp, and the guard still refuses
    readings older than five seconds. A failed read leaves no reading, so the
    guard fails closed.
    """

    def __init__(self, host, interval=0.25):
        self.host, self.interval = host, interval
        self.lock = threading.Lock()
        self.values = {"priority": None, "memory": None}
        self.stop = threading.Event()
        self.thread = None

    def _sample(self):
        for name in ("priority", "memory"):
            try:
                value = getattr(self.host, name)()
            except Exception:
                value = None
            with self.lock:
                self.values[name] = value

    def start(self):
        self._sample()

        def watch():
            while not self.stop.wait(self.interval):
                self._sample()

        self.thread = threading.Thread(target=watch, daemon=True)
        self.thread.start()

    def _read(self, name):
        with self.lock:
            value = self.values[name]
        if value is None:
            raise RuntimeError(f"no {name} reading")
        return value

    def priority(self):
        return self._read("priority")

    def memory(self):
        return self._read("memory")

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=2)


def _bounded_observation(call, timeout=0.1):
    result = []
    completed = threading.Event()

    def observe():
        try:
            result.append((True, call()))
        except Exception as exc:
            result.append((False, exc))
        finally:
            completed.set()

    threading.Thread(target=observe, daemon=True).start()
    if not completed.wait(timeout):
        return False, None
    return result[0]


def _reviewer_supervisor_refusal(
    services,
    spec,
    activity,
    memory_sampled_at,
    swap_history,
    admission,
    emit_memory,
    emit_invalid_memory,
    *,
    allow_warning=False,
    allow_swap_growth=False,
):
    """Keep safety checks live while the owned worker waits in blocking HTTP."""
    mono = services.clock.monotonic()
    now = services.clock.now()
    local = now.astimezone(EASTERN)
    if not (local.hour >= 22 or local.hour < 6):
        return "operational_abort", "night_window", mono, True, memory_sampled_at
    if not Guard.window_open(spec, now):
        return "operational_abort", "window_closed", mono, True, memory_sampled_at

    known, closed, signal_at = activity.state(time.monotonic())
    if not known:
        return "setup_failure", "priority_unknown", mono, False, memory_sampled_at
    if closed:
        at = signal_at if signal_at >= 0 else mono
        return "operational_abort", "captain_activity", at, signal_at >= 0, memory_sampled_at
    ok, priority = _bounded_observation(services.host.priority)
    if not ok:
        known, closed, at = activity.state(time.monotonic())
        if known and closed:
            return "operational_abort", "captain_activity", at, at >= 0, memory_sampled_at
        return "setup_failure", "priority_unknown", mono, False, memory_sampled_at
    mono = services.clock.monotonic()
    known, closed, at = activity.state(time.monotonic())
    if not known:
        return "setup_failure", "priority_unknown", mono, False, memory_sampled_at
    if closed:
        return "operational_abort", "captain_activity", at, at >= 0, memory_sampled_at
    try:
        reason, signal_at = Guard.priority_state(spec, priority, mono)
    except Stop:
        return "setup_failure", "priority_unknown", mono, False, memory_sampled_at
    if reason:
        if reason == "captain_activity":
            return (
                "operational_abort",
                reason,
                signal_at if signal_at is not None else mono,
                signal_at is not None,
                memory_sampled_at,
            )
        return "operational_abort", reason, mono, True, memory_sampled_at

    if mono - memory_sampled_at >= 2:
        ok, reading = _bounded_observation(services.host.memory)
        if not ok:
            known, closed, at = activity.state(time.monotonic())
            if known and closed:
                return "operational_abort", "captain_activity", at, at >= 0, memory_sampled_at
            return "setup_failure", "invalid_reading", mono, False, memory_sampled_at
        mono = services.clock.monotonic()
        known, closed, at = activity.state(time.monotonic())
        if not known:
            return "setup_failure", "priority_unknown", mono, False, memory_sampled_at
        if closed:
            return "operational_abort", "captain_activity", at, at >= 0, memory_sampled_at
        try:
            Guard.validate_reading(
                spec,
                reading,
                mono,
                admission=admission,
                allow_warning=allow_warning,
                allow_swap_growth=allow_swap_growth,
                swaps=swap_history,
                emit=emit_memory,
            )
        except Stop as stop:
            if stop.reason == "invalid_reading":
                emit_invalid_memory()
            signal_known = stop.reason not in {"invalid_reading", "stale_reading"}
            return stop.outcome, stop.reason, mono, signal_known, mono
        memory_sampled_at = mono
    return None, None, None, True, memory_sampled_at


def _drain_registration_pipe(parent, consume):
    """Drain a late worker registration until EOF, a closed pipe, or its deadline."""
    until = time.monotonic() + 0.25
    while time.monotonic() < until and parent.poll(0.025):
        try:
            kind, data = parent.recv()
        except EOFError:
            break
        if kind != "event":
            continue
        consume(data)
        try:
            parent.send("durable")
        except (EOFError, BrokenPipeError, ConnectionResetError):
            break
        if data[0] == "gateway_run":
            break


def _pilot_builder_load_exemption(swap, builder, pilot_live, until):
    if not pilot_live:
        return False
    try:
        return swap.resident(builder, until=until) is False
    except Exception:
        return False


def run_attempt(spec: Spec, actions, services: Services, records: Records):
    """The calling process is the independent finalizer, never the model worker.

    Only the in-process fakes and explicitly admitted live adapters are admitted.
    All child tools belong to one owned group. A dead or blocked worker cannot
    prevent terminal closure. Staged upstream release is owned by the parent.
    """
    spec.validate()
    with records.claim(spec.attempt_id) as lock:
        records.start(spec, services.clock.now())
        try:
            transport_policy = policy(services, spec)
        except Stop as stop:
            return records.finish(spec.attempt_id, services.clock.now(), stop.outcome, stop.reason)
        records.event(spec.attempt_id, "network_policy", transport_policy)
        staged = transport_policy["mode"] == "staged-pascal-mock-only"
        hermes_live = transport_policy["mode"] == "hermes-night-live"
        ollama_reviewer = transport_policy["mode"] == "ollama-calibration-night-live"
        pilot_live = transport_policy["mode"] == "pilot-night-live"
        # The worker can block in synchronous Ollama calls, so the parent keeps
        # every safety check live itself. Hermes runs are owned by the parent too.
        parent_guard = ollama_reviewer or pilot_live
        hermes_runs = hermes_live or pilot_live
        monitored_transport = staged or hermes_live or ollama_reviewer or pilot_live
        pilot_builder_eligible = _pilot_builder_load_exemption(
            services.swap,
            spec.models[0][0],
            pilot_live,
            time.monotonic() + spec.limits.elapsed_seconds,
        )
        control = None
        sampler = None
        ctx = multiprocessing.get_context("fork")
        parent, child = ctx.Pipe()
        process = ctx.Process(
            target=_worker,
            args=(
                child,
                lock,
                parent.fileno(),
                os.getpid(),
                spec,
                records,
                services,
                actions if hasattr(actions, "drive") else tuple(actions),
                pilot_builder_eligible,
            ),
        )
        ready = False
        browser_receipts = []
        result = None
        # The supervisor uses OS time only as a backstop against a broken service
        # that violates the nonblocking protocol. Business time is injected.
        supervisor_started = time.monotonic()
        deadline = supervisor_started + spec.limits.elapsed_seconds - CLEANUP_SECONDS
        cancel_os_started = None
        signal_known = True
        memory_sampled_at = time.monotonic()
        swap_history = []
        parent_admission = True
        pilot_builder_loading = False
        try:
            if staged:
                # Construct before fork, start the monitor only after fork.
                # No monitor thread or network client lock is inherited live.
                control = OwnedControl(services.gateway)
            elif hermes_live:
                control = HermesControl(services.gateway)
            elif ollama_reviewer:
                control = OllamaControl()
            elif pilot_live:
                control = PilotControl(services.gateway)
            process.start()
            child.close()
            if monitored_transport:
                services.activity_monitor.start()
            if pilot_live:
                # Started after the fork, so no sampler thread is inherited.
                sampler = ParentSampler(services.host)
                sampler.start()
                guarded = SimpleNamespace(clock=services.clock, host=sampler)
            else:
                guarded = services

            def register(data):
                """Parent-side accounting for one durable worker event."""
                if staged and data[0] == "request":
                    control.register(data[1]["id"])
                if hermes_live and data[0] == "request":
                    control.register(data[1]["id"])
                if pilot_live and data[0] == "request":
                    control.register(data[1]["id"], data[1].get("role", "builder"))
                if hermes_runs and data[0] == "gateway_run":
                    control.register_run(data[1]["request_id"], data[1]["run_id"])
                if hermes_live and data[0] == "reply":
                    control.completed(data[1]["request_id"])
                if pilot_live and data[0] == "review_swap":
                    control.review_swap(data[1])
                if pilot_live and data[0] == "reply":
                    control.completed(data[1]["request_id"], data[1])
                if ollama_reviewer and data[0] == "request":
                    control.register(data[1]["id"])
                if ollama_reviewer and data[0] == "reply":
                    control.completed_response(data[1]["request_id"], data[1])

            def drain_run_registration():
                """Record a just-created Hermes run so its stop is owned."""

                def consume(data):
                    records.event(spec.attempt_id, *data)
                    register(data)

                _drain_registration_pipe(parent, consume)

            while time.monotonic() < deadline:
                if parent_guard:
                    refusal = _reviewer_supervisor_refusal(
                        guarded,
                        spec,
                        services.activity_monitor.activity,
                        memory_sampled_at,
                        swap_history,
                        parent_admission,
                        lambda kind, reading: records.event(spec.attempt_id, kind, reading),
                        lambda: records.event(spec.attempt_id, "error", {"type": "InvalidReading"}),
                        allow_warning=pilot_live,
                        allow_swap_growth=pilot_builder_loading,
                    )
                    outcome, reason, signal_at, signal_known, memory_sampled_at = refusal
                    if reason is not None:
                        cancel_os_started = signal_at if signal_known else time.monotonic()
                        if pilot_live and ready:
                            drain_run_registration()
                        control.cancel()
                        result = (outcome, reason, services.clock.now())
                        break
                elif monitored_transport:
                    known, closed, at = services.gateway.activity.state()
                    if not known or closed:
                        signal_known = known and at >= 0
                        cancel_os_started = at if signal_known else time.monotonic()
                        if hermes_live:
                            drain_run_registration()
                        control.cancel()
                        result = (
                            "operational_abort" if known else "setup_failure",
                            "captain_activity" if known else "priority_unknown",
                            services.clock.now(),
                        )
                        break
                if parent.poll(0.05):
                    try:
                        kind, data = parent.recv()
                    except EOFError:
                        break
                    if kind == "ready":
                        ready = True
                        records.event(spec.attempt_id, "worker", {"pid": process.pid})
                        parent.send("continue")
                    elif kind == "event":
                        event_kind, event_data = data[:2]
                        if (
                            pilot_live
                            and event_kind == "request"
                            and event_data.get("role") == "builder"
                            and pilot_builder_eligible
                        ):
                            pilot_builder_loading = True
                            pilot_builder_eligible = False
                        if pilot_live and event_kind == "reply":
                            pilot_builder_loading = False
                            pilot_builder_eligible = False
                        if parent_guard and event_kind == "memory" and not Guard.valid_reading(event_data):
                            records.event(spec.attempt_id, "error", {"type": "InvalidReading"})
                            parent.send("durable")
                            result = (
                                "setup_failure" if parent_admission else "failed",
                                "invalid_reading",
                                services.clock.now(),
                            )
                            break
                        try:
                            records.event(spec.attempt_id, *data)
                        except Stop as stop:
                            result = (stop.outcome, stop.reason, services.clock.now())
                            break
                        if data[0] == "checker_started":
                            browser_receipts.append(data[1]["ownership_path"])
                        register(data)
                        guard_refusal = None
                        if parent_guard and data[0] == "memory":
                            try:
                                Guard.validate_reading(
                                    spec,
                                    data[1],
                                    time.monotonic(),
                                    admission=parent_admission,
                                    allow_warning=pilot_live,
                                    allow_swap_growth=pilot_builder_loading,
                                    swaps=swap_history,
                                    emit=lambda *_: None,
                                )
                            except Stop as stop:
                                guard_refusal = (stop.outcome, stop.reason, services.clock.now())
                        if parent_guard and data[0] == "network_policy":
                            parent_admission = False
                        if monitored_transport and data[0] == "cleanup_started":
                            signal_known = signal_known and data[1].get("signal_time_known") is True
                            if data[1].get("source_time_os_monotonic"):
                                cancel_os_started = data[1]["at"]
                            elif cancel_os_started is None:
                                cancel_os_started = time.monotonic()
                            control.cancel()
                        parent.send("durable")
                        if guard_refusal is not None:
                            result = guard_refusal
                            break
                    elif kind == "terminal":
                        result = data
                        break
                elif not process.is_alive():
                    break
            if result is None:
                if time.monotonic() >= deadline:
                    records.event(
                        spec.attempt_id,
                        "supervisor_backstop",
                        {"seconds": time.monotonic() - supervisor_started},
                    )
                result = (
                    "failed",
                    "elapsed_limit" if time.monotonic() >= deadline else "worker_crash",
                    services.clock.now(),
                )
        finally:
            if cancel_os_started is None:
                cancel_os_started = time.monotonic()
            local_complete = False
            try:
                if process.pid is not None:
                    _kill_owned_group(process, ready)
                if browser_receipts:
                    from .checker import cleanup_browser

                    cleaned = all(cleanup_browser(p) for p in browser_receipts)
                    records.event(spec.attempt_id, "browser_cleanup", {"complete": cleaned})
                    if not cleaned:
                        result = ("setup_failure", "browser_cleanup_failed", services.clock.now())
                local_complete = True
            finally:
                parent.close()
                child.close()
                if result is None:
                    result = ("failed", "supervisor_interrupted", services.clock.now())
                if monitored_transport:
                    try:
                        if control is not None:
                            cleanup = control.finish(
                                local_complete=local_complete,
                                started=cancel_os_started,
                                signal_known=signal_known,
                            )
                            records.event(spec.attempt_id, "transport_cleanup", cleanup)
                            if parent_guard and result[1] in {
                                "captain_activity",
                                "protected_job",
                                "night_window",
                                "window_closed",
                                "lease_lost",
                                "35b_eval",
                                "night_admission_lost",
                                "priority_unknown",
                                "memory_pressure",
                                "mains_lost",
                                "memory_headroom",
                                "elapsed_limit",
                            }:
                                records.event(
                                    spec.attempt_id,
                                    "cancellation",
                                    {
                                        "request_ids": cleanup["request_ids"],
                                        "request_ack": cleanup["local_complete"],
                                        "server_release_proven": cleanup["upstream_released"],
                                        "seconds": cleanup["seconds"],
                                        "signal_at": cancel_os_started,
                                        "signal_time_known": signal_known,
                                        "target_met": cleanup["target_met"],
                                        "reason": result[1],
                                    },
                                )
                            if not cleanup["local_complete"]:
                                result = ("failed", "reviewer_worker_cleanup_failed", services.clock.now())
                            elif not cleanup["upstream_released"]:
                                reason = (
                                    "hermes_run_ownership_unknown"
                                    if cleanup.get("unknown_request_ids")
                                    else "upstream_release_unproven"
                                )
                                outcome = (
                                    "setup_failure" if reason == "hermes_run_ownership_unknown" else "failed"
                                )
                                result = (outcome, reason, services.clock.now())
                    finally:
                        if sampler is not None:
                            sampler.close()
                        services.activity_monitor.close()
                    records.event(spec.attempt_id, "elapsed", time.monotonic() - supervisor_started)
                    result = (result[0], result[1], services.clock.now())
                record = records.finish(spec.attempt_id, result[2], result[0], result[1])
        return record
