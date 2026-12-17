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
    run_id: str | None = None
    status_read_error: Exception | None = None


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
        if not math.isfinite(deadline) or not time.monotonic() < deadline <= time.monotonic() + 120:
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
                    or not (p.reply is not None and not p.cancel_requested.is_set() or p.released.is_set())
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
                            raise RuntimeError("activity closed before upstream dispatch")
                        self._remaining(deadline)
                        result = self._exchange("POST", "/playground/v1/requests", payload, pending)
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
        return all(p.finished.is_set() and p.released.is_set() for p in self.pending.values())


class HermesRunError(RuntimeError):
    """Hermes reported a terminal run status other than completed.

    The message stays "Hermes run did not complete"; Hermes's own status and
    error text ride along as evidence only.
    """

    def __init__(self, message, *, status=None, run_error=None):
        super().__init__(message)
        self.status, self.run_error = status, run_error


class HermesRunFailed(RuntimeError):
    """What poll() raises for a failed run; same text and type family as before.

    `evidence` holds the underlying exception and, for a terminal Hermes
    failure, the run's own error text. It is additional detail only.
    """

    def __init__(self, message, evidence):
        super().__init__(message)
        self.evidence = evidence


class HermesGateway:
    """Hermes v0.23 API-server client for explicitly admitted night attempts.

    The API key and loopback URL are supplied by the caller. This adapter never
    reads a Hermes home, environment file, or credential store.
    """

    transport = "playground-p5-hermes-v023"
    TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted"})
    RELEASED = frozenset({"completed", "failed", "cancelled"})

    def __init__(self, profile, activity, endpoint, api_key):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or not parsed.port
            or parsed.username
            or parsed.password
            or parsed.path.rstrip("/") != "/p/playground"
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Hermes API must use the named Playground profile on loopback")
        if not isinstance(api_key, str) or not api_key.strip() or "\n" in api_key:
            raise ValueError("explicit Hermes API key required")
        self.profile, self.activity = profile, activity
        self.port, self.prefix, self.api_key = parsed.port, "/p/playground", api_key
        provider = profile.config["model"]["provider"]
        model = profile.config["model"]["default"]
        self.models = ((model, digest(f"hermes-v0.23:{profile.hash}:{provider}:{model}")),)
        self.pending = {}
        self.lock = threading.RLock()
        self.run_id_callback = None
        self.owner = "playground-" + uuid.uuid4().hex

    def _exchange(self, method, path, payload=None, *, timeout=0.25, idempotency_key=None):
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {
            "Authorization": "Bearer " + self.api_key,
            "Content-Type": "application/json",
            "Connection": "close",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, self.prefix + path, body, headers)
            response = connection.getresponse()
            data = response.read(MAX_REPLY_BYTES + 1)
            if response.status not in (200, 202) or len(data) > MAX_REPLY_BYTES:
                raise RuntimeError(f"Hermes API returned HTTP {response.status}")
            value = json.loads(data) if data else {}
            if not isinstance(value, (dict, list)):
                raise RuntimeError("invalid Hermes API response")
            return value
        finally:
            connection.close()

    def identity(self):
        self.profile.verify()
        capabilities = self._exchange("GET", "/v1/capabilities")
        features = capabilities.get("features", {})
        if (
            capabilities.get("platform") != "hermes-agent"
            or not isinstance(features, dict)
            or any(features.get(name) is not True for name in ("run_submission", "run_status", "run_stop"))
        ):
            raise RuntimeError("Hermes v0.23 run API capabilities are unavailable")
        toolset_response = self._exchange("GET", "/v1/toolsets")
        toolsets = toolset_response.get("data") if isinstance(toolset_response, dict) else None
        if not isinstance(toolsets, list) or any(
            not isinstance(item, dict)
            or type(item.get("enabled")) is not bool
            or not isinstance(item.get("tools"), list)
            or (item["enabled"] and bool(item["tools"]))
            for item in toolsets
        ):
            raise RuntimeError("Hermes Playground profile exposes an enabled toolset")
        skill_response = self._exchange("GET", "/v1/skills")
        skills = skill_response.get("data") if isinstance(skill_response, dict) else None
        if (
            not isinstance(skills, list)
            or len(skills) != 1
            or not isinstance(skills[0], dict)
            or skills[0].get("name") != "playground-safety"
        ):
            raise RuntimeError("Hermes Playground profile skills differ from the frozen profile")
        return self.profile.hash, self.models

    def request_payload(self, prompt, cap, request_id):
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise ValueError("invalid request id")
        self.profile.verify()
        if not isinstance(prompt, str) or len(prompt.encode()) > 65536:
            raise ValueError("request exceeds bounded prompt size")
        if type(cap) is not int or not 0 < cap <= self.profile.config["model"]["reply_tokens"]:
            raise ValueError("invalid reply cap")
        system = (self.profile.root / "SOUL.md").read_text()
        skill = (self.profile.root / "skills/playground-safety/SKILL.md").read_text()
        config = self.profile.config["model"]
        return {
            "input": prompt,
            "instructions": system + "\n" + skill,
            "model": config["default"],
            "provider": config["provider"],
            "model_options": {"reasoning": {"enabled": config["thinking"]}},
            "session_id": request_id,
        }

    def begin(self, request_id, prompt, cap, deadline):
        if not time.monotonic() < deadline <= time.monotonic() + 7200:
            raise ValueError("invalid Hermes run deadline")
        payload = self.request_payload(prompt, cap, request_id)
        idem = "playground-" + digest([self.owner, request_id])
        with self.lock:
            if request_id in self.pending:
                raise ValueError("request id cannot be reused")
            pending = self.pending[request_id] = Pending()

        def create_run():
            try:
                known, closed, _ = self.activity.state()
                if not known or closed or pending.cancel_requested.is_set():
                    raise RuntimeError("activity closed before Hermes run dispatch")
                created = self._exchange("POST", "/v1/runs", payload, timeout=1.0, idempotency_key=idem)
                run_id = created.get("run_id")
                if not isinstance(run_id, str) or not run_id:
                    raise RuntimeError("Hermes run response omitted run_id")
                pending.run_id = run_id
                if self.run_id_callback is not None:
                    self.run_id_callback(request_id, run_id)
                while time.monotonic() < deadline and not pending.cancel_requested.is_set():
                    status = self._read_status(run_id, pending, deadline)
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Hermes run deadline expired")
                    state = status.get("status")
                    if state in self.TERMINAL:
                        if state != "completed":
                            raise HermesRunError(
                                "Hermes run did not complete",
                                status=state,
                                run_error=self._detail_text(status.get("error")),
                            )
                        runtime = status.get("runtime", {})
                        if (
                            runtime.get("provider") != payload["provider"]
                            or runtime.get("model") != payload["model"]
                        ):
                            raise RuntimeError("Hermes served a different model or provider")
                        output, usage = status.get("output"), status.get("usage", {})
                        tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
                        if not isinstance(output, str) or type(tokens) is not int or tokens < 0:
                            raise RuntimeError("invalid completed Hermes run")
                        if tokens > cap:
                            raise RuntimeError("Hermes run exceeded the reply token cap")
                        pending.reply = Reply(request_id, output, tokens)
                        pending.released.set()
                        return
                    time.sleep(0.1)
                if not pending.cancel_requested.is_set():
                    raise TimeoutError("Hermes run deadline expired")
            except Exception as exc:
                pending.error = exc
            finally:
                pending.finished.set()

        pending.thread = threading.Thread(target=create_run, daemon=True)
        pending.thread.start()

    def _read_status(self, run_id, pending, deadline):
        """One run-status read. A socket timeout earns exactly one more read of the same run.

        The read is read-only. A busy gateway (Hermes sets an agent up
        synchronously) can miss the short socket timeout while the run is
        healthy. The deadline and cancellation are checked again before the
        extra read; a second timeout, or any other error, fails as before.
        """
        path = "/v1/runs/" + quote(run_id, safe="")

        def read(timeout):
            try:
                return self._exchange("GET", path, timeout=timeout)
            except Exception as exc:
                if pending.status_read_error is None:
                    pending.status_read_error = exc
                raise

        try:
            return read(0.25)
        except TimeoutError:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or pending.cancel_requested.is_set():
                raise
        return read(min(0.25, remaining))

    def _detail_text(self, value):
        """Text for a record, with this client's key removed."""
        if not isinstance(value, str):
            return None
        return value.replace(self.api_key, "***")

    def request_timeout_evidence(self, request_id):
        """The first status-read error observed for a request that reached its deadline."""
        pending = self.pending.get(request_id)
        error = pending.status_read_error if pending is not None else None
        if error is None:
            return None
        evidence = {"type": type(error).__name__, "message": self._detail_text(str(error))}
        if pending.run_id:
            evidence["hermes_run_id"] = pending.run_id
        return evidence

    def _evidence(self, pending):
        """What the record keeps about a failed run, beyond the generic failure text."""
        error = pending.error
        evidence = {
            "cause_type": type(error).__name__,
            "cause_message": self._detail_text(str(error)),
        }
        if pending.run_id:
            evidence["hermes_run_id"] = pending.run_id
        if isinstance(error, HermesRunError):
            evidence["hermes_run_status"] = error.status
            evidence["hermes_run_error"] = error.run_error
        return evidence

    def poll(self, request_id):
        pending = self.pending[request_id]
        if pending.cancel_requested.is_set() or not pending.finished.is_set():
            return None
        if pending.error:
            raise HermesRunFailed("Hermes run failed", self._evidence(pending)) from pending.error
        return pending.reply

    def _stop(self, pending):
        until = time.monotonic() + 1.5
        try:
            if pending.run_id:
                path = "/v1/runs/" + quote(pending.run_id, safe="")
                try:
                    status = self._exchange("GET", path, timeout=0.25)
                except Exception:
                    status = {}
                if status.get("status") not in self.RELEASED:
                    self._exchange("POST", path + "/stop", {}, timeout=0.25)
                while time.monotonic() < until:
                    status = self._exchange("GET", path, timeout=0.25)
                    if status.get("status") in self.RELEASED:
                        pending.released.set()
                        return
                    time.sleep(0.05)
        except Exception:
            pass

    def cancel(self, request_id):
        with self.lock:
            pending = self.pending.get(request_id)
            if pending is None:
                return False
            pending.cancel_requested.set()
            if not pending.control_started:
                pending.control_started = True
                pending.control = threading.Thread(target=self._stop, args=(pending,), daemon=True)
                pending.control.start()
            return pending.finished.is_set() and pending.released.is_set()

    def stop_run(self, run_id):
        path = "/v1/runs/" + quote(run_id, safe="")
        try:
            status = self._exchange("GET", path)
            if status.get("status") not in self.RELEASED:
                self._exchange("POST", path + "/stop", {})
            return True
        except Exception:
            return False

    def run_terminal(self, run_id):
        try:
            status = self._exchange("GET", "/v1/runs/" + quote(run_id, safe=""))
            return status.get("status") in self.RELEASED
        except Exception:
            return False

    def close(self):
        for request_id in tuple(self.pending):
            self.cancel(request_id)
        until = time.monotonic() + 2
        for pending in self.pending.values():
            for thread in (pending.thread, pending.control):
                if thread:
                    thread.join(max(0, until - time.monotonic()))
        return all(p.finished.is_set() and p.released.is_set() for p in self.pending.values())


def digest(value):
    import hashlib

    encoded = value.encode() if isinstance(value, str) else json.dumps(value, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()
