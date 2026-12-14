"""Immutable attempt inputs and nonblocking service boundaries."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Protocol


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def utc_instant(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Limits:
    requests: int = 16
    tool_calls: int = 64
    reply_tokens: int = 2048
    request_seconds: float = 120
    tool_seconds: float = 30
    elapsed_seconds: float = 1200
    tool_gib: float = 2

    def validate(self, mode):
        for value in asdict(self).values():
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError("limits must be finite and positive")
        if any(type(v) is not int for v in (self.requests, self.tool_calls, self.reply_tokens)):
            raise ValueError("counts must be integers")
        if not 1 <= self.tool_gib <= 3:
            raise ValueError("P1 tools must declare 1-3 GiB")
        if self.elapsed_seconds > (1200 if mode == "day" else 7200):
            raise ValueError("elapsed cap exceeds the day/night contract")
        if max(self.request_seconds, self.tool_seconds) > self.elapsed_seconds:
            raise ValueError("request/tool deadline exceeds attempt deadline")
        if self.elapsed_seconds <= 2:
            raise ValueError("attempt must leave two seconds for cleanup")


ARMS = ("full", "solo", "single", "calibration")


@dataclass(frozen=True)
class Review:
    """P4R review-loop configuration, bound into the approved attempt inputs.

    One shared attempt clock (Limits.elapsed_seconds) covers both roles. Each
    role has its own request allowance; their sum must fit Limits.requests.

    repair_rounds is None for the open-ended P4R loop. The diagnostician pilot
    sets it: 0 for the single arm (the first draft, checked once) and 1 for the
    solo and full arms (one repair round after a failed first draft).
    """

    arm: str
    builder_requests: int = 60
    reviewer_requests: int = 20
    reviewer_profile_hash: str | None = None
    reviewer_models: tuple[tuple[str, str], ...] = ()
    comparison_reviewer_models: tuple[tuple[str, str], ...] = ()
    comparison_reviewer_profile_hash: str | None = None
    builder_steps: int = 4
    repair_rounds: int | None = None

    def validate(self, limits, rung):
        if self.arm not in ARMS:
            raise ValueError("unknown review arm")
        counts = (self.builder_requests, self.reviewer_requests, self.builder_steps)
        if any(type(v) is not int or v < 0 for v in counts) or self.builder_steps < 1:
            raise ValueError("review allowances must be non-negative integers")
        if self.builder_requests + self.reviewer_requests > limits.requests:
            raise ValueError("role allowances exceed the attempt request limit")
        if self.repair_rounds is not None and (type(self.repair_rounds) is not int or self.repair_rounds < 0):
            raise ValueError("repair rounds must be a non-negative integer")
        if self.arm == "calibration" and self.repair_rounds is not None:
            raise ValueError("calibration has no repair rounds")
        if (self.arm == "single") != (self.repair_rounds == 0):
            raise ValueError("the single arm is exactly one round with no repair")
        reviewed = self.arm in ("full", "calibration")
        if reviewed != bool(self.reviewer_models) or reviewed != bool(self.reviewer_profile_hash):
            raise ValueError("reviewed arms need a resolved reviewer; solo has none")
        if self.arm == "single" and self.reviewer_requests:
            raise ValueError("the single arm has no reviewer allowance")
        comparison = self.arm in ("solo", "single")
        if comparison != bool(self.comparison_reviewer_models) or comparison != bool(
            self.comparison_reviewer_profile_hash
        ):
            raise ValueError("solo baselines need the current comparison reviewer identity")
        if any(not tag or not sha for tag, sha in self.reviewer_models):
            raise ValueError("reviewer models require resolved tags and digests")
        if reviewed and self.reviewer_requests < 1:
            raise ValueError("reviewed arms need a reviewer allowance")
        if self.arm == "solo" and self.reviewer_requests:
            raise ValueError("solo baselines have no reviewer allowance")
        if self.arm == "calibration" and (self.builder_requests or rung != 0):
            raise ValueError("calibration is unscored rung 0 work with no builder")
        if self.arm != "calibration" and self.builder_requests < 1:
            raise ValueError("build arms need a builder allowance")


@dataclass(frozen=True)
class Approval:
    reference: str
    approved_at: datetime
    actor: str
    binding: str


@dataclass(frozen=True)
class Spec:
    attempt_id: str
    mode: str
    rung: int
    theme: str
    brief: str
    profile: str
    profile_hash: str
    models: tuple[tuple[str, str], ...]
    window_start: datetime
    window_end: datetime
    limits: Limits = field(default_factory=Limits)
    approval: Approval | None = None
    admission_reference: str | None = None
    parent_attempt: str | None = None
    parent_bundle_hash: str | None = None
    shelf_manifest: tuple[tuple[str, str], ...] = ()
    skill_hashes: tuple[tuple[str, str], ...] = ()
    previous_errors: tuple[str, ...] = ()
    effective_settings: tuple[tuple[str, str], ...] = ()
    unsupported_settings: tuple[str, ...] = ()
    review: Review | None = None

    def validate(self):
        if self.mode not in ("day", "night") or type(self.rung) is not int or self.rung < 0:
            raise ValueError("invalid mode or rung")
        if not self.attempt_id or not self.profile_hash or not self.models:
            raise ValueError("identity, configuration hash and models are required")
        if any(not tag or not sha for tag, sha in self.models):
            raise ValueError("models require resolved tags and digests")
        if utc_instant(self.window_end) <= utc_instant(self.window_start):
            raise ValueError("empty window")
        self.limits.validate(self.mode)
        if self.review is not None:
            self.review.validate(self.limits, self.rung)

    def binding(self):
        """Approval binds all work inputs, settings, limits and the exact window."""
        values = asdict(self)
        for key in ("attempt_id", "parent_attempt", "approval", "admission_reference"):
            values.pop(key)
        if values["review"] is None:
            values.pop("review")  # Keeps pre-P4R bindings unchanged.
        elif values["review"]["repair_rounds"] is None:
            values["review"].pop("repair_rounds")  # Keeps pre-pilot bindings unchanged.
        values["window_start"] = self.window_start.isoformat()
        values["window_end"] = self.window_end.isoformat()
        return digest(values)


@dataclass(frozen=True)
class Reading:
    at: float
    free_gib: float
    swap_gib: float = 0
    pressure: str = "normal"
    mains: bool = True
    awake_seconds: float = 7200
    own_gib: float = 0
    tool_gib: float = 0
    cause: str = "unknown"  # Only affirmative external evidence avoids a failure.
    pressure_at: float | None = None


@dataclass(frozen=True)
class Priority:
    at: float
    captain_active: bool = False
    captain_at: float | None = None
    lease_valid: bool = True
    known: bool = True
    protected_in_seconds: float | None = None
    protected_active: bool = False
    standup_finished: bool = True
    handback_recorded: bool = True
    night_admitted: bool = True
    eval_35b_active: bool = False


@dataclass(frozen=True)
class Reply:
    request_id: str
    text: str
    tokens: int
    cut_off: bool = False
    problem: str | None = None
    transport_complete: bool = False


@dataclass(frozen=True)
class Request:
    prompt: str


@dataclass(frozen=True)
class Tool:
    operation: str
    path: str
    content: str = ""


class Clock(Protocol):
    def now(self) -> datetime: ...
    def monotonic(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class Host(Protocol):
    def memory(self) -> Reading: ...
    def priority(self) -> Priority: ...


class Gateway(Protocol):
    """All methods must be nonblocking. cancel addresses one owned request only.

    The supervisor supplies a process-kill backstop for a broken implementation.
    The only transport beyond the in-process fake is the frozen Pascal mock
    adapter. Its cancellation requires both local completion and upstream release.
    """

    transport: str

    def identity(self) -> tuple[str, tuple[tuple[str, str], ...]]: ...
    def begin(self, request_id: str, prompt: str, cap: int, deadline: float) -> None: ...
    def poll(self, request_id: str) -> Reply | None: ...
    def cancel(self, request_id: str) -> bool: ...


class Reviewer(Gateway, Protocol):
    """The P4R reviewer conversation. begin() also receives checker screenshots.

    Images are private checker descriptors (path, sha256, seed). In P4R only the
    in-process fake implements this; a live reviewer transport is later work.
    """

    def begin(self, request_id: str, prompt: str, cap: int, deadline: float, images: tuple = ()) -> None: ...


class Checker(Protocol):
    version: str

    def setup(self) -> bool: ...
    def check(self) -> dict[str, bool]: ...


class Tools(Protocol):
    def setup(self) -> bool: ...
    def begin(self, tool: Tool) -> dict | None: ...
    def poll(self) -> dict | None: ...
    def cancel(self) -> bool: ...
