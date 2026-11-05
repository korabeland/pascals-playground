"""P1 Gateway interface over the staged, mock-only owned-request protocol.

Every network operation runs outside the runner's poll/cancel methods. No
Hermes environment, credentials, proxy settings or personal state are read.
The peer MUST acknowledge upstream release, not merely receipt of cancellation.
This protocol is not claimed to exist in the installed Hermes or Ollama.
"""

from __future__ import annotations

import http.client
import json
import math
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit


MAX_REPLY_BYTES = 262144


@dataclass(frozen=True)
class Reply:
    request_id: str
    text: str
    tokens: int
    cut_off: bool = False


@dataclass
class Pending:
    connection: object = None
    socket: object = None
    reply: object = None
    error: object = None
    cancel_requested: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)
    control_started: bool = False
    thread: object = None
    control: object = None


class Gateway:
    transport = "playground-p2-mock-http"  # Never impersonate P1's in-process fake.

    def __init__(self, profile, activity, endpoint, identity):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or not parsed.port
            or parsed.port < 1024
            or parsed.port == 11434
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("only an explicit loopback mock endpoint is permitted")
        self.profile, self.activity = profile, activity
        self.port = parsed.port
        if (
            identity.get("protocol") != "playground-p2-mock-v1"
            or identity.get("profile_hash") != profile.hash
            or identity.get("model") != profile.config["model"]["default"]
            or not str(identity.get("model_digest", "")).startswith("mock:")
        ):
            raise ValueError("mock identity must bind the frozen profile and model")
        self.models = ((identity["model"], identity["model_digest"]),)
        self.peer_identity = dict(identity)
        self.owner = "playground-" + uuid.uuid4().hex
        self.pending = {}
        self.lock = threading.RLock()

    def identity(self):
        self.profile.verify()
        return self.profile.hash, self.models

    @staticmethod
    def _remaining(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("staged model request deadline expired")
        return remaining

    def _exchange(self, method, path, payload=None, pending=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=0.25)
        try:
            connection.connect()
            if pending is not None:
                with self.lock:
                    pending.connection = connection
                    pending.socket = connection.sock
                    if pending.cancel_requested.is_set():
                        return None
                connection.sock.settimeout(self._remaining(payload["deadline"]))
            connection.request(
                method,
                path,
                json.dumps(payload).encode() if payload is not None else None,
                {"Content-Type": "application/json", "Connection": "close"},
            )
            response = connection.getresponse()
            data = response.read(MAX_REPLY_BYTES + 1)
            if response.status != 200 or len(data) > MAX_REPLY_BYTES:
                raise RuntimeError("invalid or oversized staged gateway response")
            if pending is not None:
                self._remaining(payload["deadline"])
            return json.loads(data)
        finally:
            connection.close()

    def begin(self, request_id, prompt, cap, deadline):
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise ValueError("invalid request id")
        if (
            not math.isfinite(deadline)
            or not time.monotonic() < deadline <= time.monotonic() + 120
        ):
            raise ValueError("invalid request deadline")
        payload = {
            "owner": self.owner,
            "request_id": request_id,
            "profile_hash": self.profile.hash,
            "deadline": deadline,
            "request": self.profile.request(prompt, cap),
        }

        def start():
            with self.lock:
                if request_id in self.pending:
                    raise ValueError("request id cannot be reused")
                if any(
                    not p.finished.is_set()
                    or not (
                        p.reply is not None
                        and not p.cancel_requested.is_set()
                        or p.released.is_set()
                    )
                    for p in self.pending.values()
                ):
                    raise RuntimeError("one Playground request at a time")
                pending = self.pending[request_id] = Pending()

                def perform():
                    try:
                        identity = self._exchange("GET", "/playground/v1/identity")
                        if identity != self.peer_identity:
                            raise RuntimeError("staged gateway identity drift")
                        known, closed, _ = self.activity.state()
                        if not known or closed or pending.cancel_requested.is_set():
                            raise RuntimeError(
                                "activity closed before upstream dispatch"
                            )
                        self._remaining(deadline)
                        result = self._exchange(
                            "POST", "/playground/v1/requests", payload, pending
                        )
                        if not pending.cancel_requested.is_set():
                            self._remaining(deadline)
                            if (
                                result["request_id"] != request_id
                                or result["owner"] != self.owner
                                or result["identity"] != self.peer_identity
                                or type(result["tokens"]) is not int
                                or result["tokens"] < 0
                                or result["tokens"] > cap
                                or not isinstance(result["text"], str)
                                or type(result["cut_off"]) is not bool
                            ):
                                raise RuntimeError("foreign or invalid model response")
                            pending.reply = Reply(
                                request_id,
                                result["text"],
                                result["tokens"],
                                result["cut_off"],
                            )
                    except Exception as exc:
                        pending.error = exc
                    finally:
                        pending.finished.set()

                pending.thread = threading.Thread(target=perform, daemon=True)
                pending.thread.start()

        self.activity.admit(start)

    def poll(self, request_id):
        with self.lock:
            pending = self.pending[request_id]
            if pending.cancel_requested.is_set():
                return None
            if not pending.finished.is_set():
                return None
            if pending.error:
                raise RuntimeError("staged model request failed") from pending.error
            return pending.reply

    def cancel(self, request_id):
        with self.lock:
            pending = self.pending.get(request_id)
            if pending is None:
                return False  # Never claim a foreign request was cancelled.
            pending.cancel_requested.set()
            if pending.socket is not None:
                try:
                    pending.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            if not pending.control_started:
                pending.control_started = True

                def release():
                    until = time.monotonic() + 1.5
                    while time.monotonic() < until:
                        try:
                            result = self._exchange(
                                "DELETE",
                                "/playground/v1/requests/" + quote(request_id, safe=""),
                                {"owner": self.owner},
                            )
                            if (
                                result.get("request_id") == request_id
                                and result.get("owner") == self.owner
                                and result.get("upstream_released") is True
                            ):
                                pending.released.set()
                                return
                        except Exception:
                            pass
                        time.sleep(0.02)

                pending.control = threading.Thread(target=release, daemon=True)
                pending.control.start()
            return pending.finished.is_set() and pending.released.is_set()

    def close(self):
        """Explicit owned cleanup; return false if any upstream release is unproven."""
        for request_id in self.pending:
            self.cancel(request_id)
        until = time.monotonic() + 2
        for pending in self.pending.values():
            for thread in (pending.thread, pending.control):
                if thread:
                    thread.join(max(0, until - time.monotonic()))
        return all(
            p.finished.is_set() and p.released.is_set() for p in self.pending.values()
        )
