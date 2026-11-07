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

    def binding(self):
        """Approval binds all work inputs, settings, limits and the exact window."""
        values = asdict(self)
        for key in ("attempt_id", "parent_attempt", "approval", "admission_reference"):
            values.pop(key)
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


class Checker(Protocol):
    version: str

    def setup(self) -> bool: ...
    def check(self) -> dict[str, bool]: ...


class Tools(Protocol):
    def setup(self) -> bool: ...
    def begin(self, tool: Tool) -> dict | None: ...
    def poll(self) -> dict | None: ...
    def cancel(self) -> bool: ...
