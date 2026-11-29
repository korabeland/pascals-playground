"""The reviewed transports and parent-owned staged cancellation.

The staged adapter is a frozen Pascal snapshot. Its network request state is
worker-local. The parent keeps a separate control client with the same owner,
registered before acknowledging each durable request intent.
"""

import time

from .fakes import FakeGateway, FakeSwap
from .gates import Stop
from .pascal.activity import PriorityHost
from .model_swap import ModelSwap
from .pascal.gateway import Gateway, HermesGateway, Pending
from .reviewer_ollama import APPROVED_MODELS, PILOT_REVIEWER_MODELS, OllamaReviewer


def _pilot_policy(services, spec):
    """The diagnostician pilot: Hermes builder, and for the full arm a 9B Ollama reviewer.

    Returns None when the attempt is not a pilot attempt on the live Hermes
    route. A pilot attempt with the wrong reviewer or swap services is refused.
    """
    gateway = services.gateway
    review = getattr(spec, "review", None)
    host = services.host
    if not (
        type(gateway) is HermesGateway
        and spec is not None
        and review is not None
        and review.repair_rounds is not None
        and review.arm in ("single", "solo", "full")
    ):
        return None
    reviewer = getattr(services, "reviewer", None)
    swap = getattr(services, "swap", None)
    identity = review.reviewer_models if review.arm == "full" else review.comparison_reviewer_models
    admitted = (
        spec.mode == "night"
        and spec.rung == 0
        and spec.limits.elapsed_seconds <= 7200
        and spec.profile_hash == gateway.profile.hash
        and spec.models == gateway.models
        and len(identity) == 1
        and identity[0][0] in PILOT_REVIEWER_MODELS
        and type(host) is PriorityHost
        and host.activity is gateway.activity
        and services.activity_monitor is not None
        and services.activity_monitor.activity is gateway.activity
        and getattr(host.host, "admits_live", lambda _: False)(spec)
    )
    reviewer_profile = (
        review.reviewer_profile_hash if review.arm == "full" else review.comparison_reviewer_profile_hash
    )
    matched = (
        type(reviewer) is OllamaReviewer
        and identity == ((reviewer.model, reviewer.model_digest),)
        and reviewer_profile == reviewer.profile_hash
        and type(swap) is ModelSwap
        and swap.builder_model == gateway.models[0][0]
        and swap.reviewer_model == reviewer.model
        and swap.port == reviewer.port
    )
    if not admitted or not matched:
        raise Stop("pilot_live_forbidden", "setup_failure")
    return {
        "mode": "pilot-night-live",
        "inference": "Hermes v0.23 authenticated local Runs API; frozen Playground profile",
        "arm": review.arm,
        "reviewer_residency": "the exact 9B reviewer is absent before every builder request",
        **(
            {
                "reviewer": "local Ollama reviewer; synchronous non-streaming request in the owned attempt worker",
                "reviewer_model": reviewer.model,
                "reviewer_digest": reviewer.model_digest,
                "screenshots": "never sent; the pilot reviewer has no calibration sign-off",
                "model_swap": "reviewer absence confirmed before builder requests; builder unloaded before "
                "reviewer requests and reloaded after confirmed reviewer unload",
            }
            if review.arm == "full"
            else {}
        ),
        "cancellation": "owned Hermes run reaches a terminal state, and the parent reaps the owned worker",
        "builder_peak_gib": host.host.peak_gib,
        "daytime_inference": "disabled",
    }


def policy(services, spec=None):
    gateway = services.gateway
    reviewer = getattr(services, "reviewer", None)
    pilot = _pilot_policy(services, spec)
    if pilot is not None:
        return pilot
    swap = getattr(services, "swap", None)
    if swap is not None and not (
        isinstance(swap, FakeSwap)
        and swap.transport == "fake"
        and isinstance(gateway, FakeGateway)
        and gateway.transport == "fake"
    ):
        raise Stop("model_swap_forbidden", "setup_failure")
    if isinstance(reviewer, OllamaReviewer):
        review = getattr(spec, "review", None)
        tenant = getattr(services.host, "host", None)
        if (
            type(gateway) is FakeGateway
            and gateway.transport == "fake"
            and spec is not None
            and spec.mode == "night"
            and spec.rung == 0
            and review is not None
            and review.arm == "calibration"
            and review.builder_requests == 0
            and len(review.reviewer_models) == 1
            and reviewer.model in APPROVED_MODELS
            and review.reviewer_models == ((reviewer.model, reviewer.model_digest),)
            and review.reviewer_profile_hash == reviewer.profile_hash
            and type(services.host) is PriorityHost
            and services.activity_monitor is not None
            and services.activity_monitor.activity is services.host.activity
            and callable(getattr(tenant, "admits_live", None))
            and tenant.admits_live(spec)
        ):
            return {
                "mode": "ollama-calibration-night-live",
                "inference": "local Ollama reviewer; synchronous non-streaming request in the owned attempt worker",
                "reviewer_model": reviewer.model,
                "reviewer_digest": reviewer.model_digest,
                "cancellation": "parent reaps the owned worker; server-side stop requires the lab canary",
                "daytime_inference": "disabled",
            }
        raise Stop("p4r_live_reviewer_forbidden", "setup_failure")
    if reviewer is not None and not (
        isinstance(reviewer, FakeGateway)
        and reviewer.transport == "fake"
        and isinstance(gateway, FakeGateway)
        and gateway.transport == "fake"
    ):
        # P4R builds the review loop against fakes only. No reviewer transport exists.
        raise Stop("p4r_live_reviewer_forbidden", "setup_failure")
    if isinstance(gateway, FakeGateway) and gateway.transport == "fake":
        return {
            "mode": "fake-services-only",
            "inference": "in-process fake; no transport",
            **({"reviewer": "in-process fake; no transport"} if reviewer is not None else {}),
        }
    if (
        type(gateway) is Gateway
        and gateway.transport == "playground-p2-mock-http"
        and type(services.host) is PriorityHost
        and services.host.activity is gateway.activity
        and services.activity_monitor is not None
        and services.activity_monitor.activity is gateway.activity
    ):
        return {
            "mode": "staged-pascal-mock-only",
            "inference": f"HTTP mock protocol on 127.0.0.1:{gateway.port}; no redirects or live models",
            "cancellation": "local worker completion AND owned upstream-release acknowledgement",
            "daytime_inference": "disabled; synthetic mocks only",
        }
    if (
        type(gateway) is HermesGateway
        and spec is not None
        and spec.mode == "night"
        and spec.rung == 0
        and spec.review is None
        and services.reviewer is None
        and spec.limits.elapsed_seconds <= 7200
        and spec.profile_hash == gateway.profile.hash
        and spec.models == gateway.models
        and type(services.host) is PriorityHost
        and services.host.activity is gateway.activity
        and services.activity_monitor is not None
        and services.activity_monitor.activity is gateway.activity
        and getattr(services.host.host, "admits_live", lambda _: False)(spec)
    ):
        return {
            "mode": "hermes-night-live",
            "inference": "Hermes v0.23 authenticated local Runs API; frozen Playground profile",
            "cancellation": "owned Hermes run reaches a terminal state and local worker exits",
            "builder_peak_gib": services.host.host.peak_gib,
            "daytime_inference": "disabled",
        }
    raise Stop("p1_live_gateway_forbidden", "setup_failure")


class OwnedControl:
    def __init__(self, gateway):
        self.gateway = Gateway(
            gateway.profile,
            gateway.activity,
            f"http://127.0.0.1:{gateway.port}",
            gateway.peer_identity,
        )
        self.gateway.owner = gateway.owner

    def register(self, request_id):
        self.gateway.pending[request_id] = Pending()

    def cancel(self):
        for request_id in self.gateway.pending:
            self.gateway.cancel(request_id)

    def finish(self, *, local_complete, started, signal_known=True):
        # A reaped owned process group proves local transport completion. It
        # does not prove that the peer stopped its upstream computation.
        if local_complete:
            for pending in self.gateway.pending.values():
                pending.finished.set()
        self.cancel()
        while time.monotonic() < started + 2:
            if all(p.released.is_set() for p in self.gateway.pending.values()):
                break
            time.sleep(0.01)
        upstream = all(p.released.is_set() for p in self.gateway.pending.values())
        elapsed = time.monotonic() - started
        return {
            "request_ids": list(self.gateway.pending),
            "local_complete": local_complete,
            "upstream_released": upstream,
            "seconds": elapsed,
            "signal_time_known": signal_known,
            "target_met": local_complete and upstream and signal_known and elapsed <= 2,
        }


class HermesControl:
    """Parent-owned stop controls for run IDs reported by the worker."""

    def __init__(self, gateway):
        self.gateway = gateway
        self.runs = {}
        self.pending = set()
        self.active = set()

    def register(self, request_id):
        self.pending.add(request_id)

    def register_run(self, request_id, run_id):
        if request_id not in self.pending or not isinstance(run_id, str) or not run_id:
            raise RuntimeError("unowned Hermes run registration")
        self.runs[request_id] = run_id
        self.active.add(request_id)

    def completed(self, request_id):
        self.active.discard(request_id)

    def cancel(self):
        for request_id in tuple(self.active):
            run_id = self.runs.get(request_id)
            if run_id is None:
                continue
            self.gateway.stop_run(run_id)

    def finish(self, *, local_complete, started, signal_known=True):
        self.cancel()
        until = started + 2
        while time.monotonic() < until:
            if all(self.gateway.run_terminal(self.runs[request_id]) for request_id in self.active):
                break
            time.sleep(0.025)
        upstream = bool(self.pending <= set(self.runs)) and all(
            self.gateway.run_terminal(self.runs[request_id]) for request_id in self.active
        )
        elapsed = time.monotonic() - started
        return {
            "request_ids": sorted(self.pending),
            "run_ids": list(self.runs.values()),
            "unknown_request_ids": sorted(self.pending - set(self.runs)),
            "local_complete": local_complete,
            "upstream_released": upstream,
            "seconds": elapsed,
            "signal_time_known": signal_known,
            "target_met": local_complete and upstream and signal_known and elapsed <= 2,
        }
