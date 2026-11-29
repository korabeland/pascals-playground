"""Synchronous, attempt-worker-owned Ollama reviewer calls.

The parent attempt supervisor owns cancellation by terminating its worker
process group. This adapter does not create a request thread or claim that a
client disconnect proves the Ollama server stopped inference.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import time
from urllib.parse import urlsplit

from .contracts import Reply
from .gates import Stop
from .review import REVIEWER_INSTRUCTIONS

MAX_PROMPT_BYTES = 262_144
MAX_RESPONSE_BYTES = 262_144
MAX_REQUEST_SECONDS = 120
INVENTORY_SECONDS = 2
APPROVED_MODELS = frozenset(
    {
        "qwen3.6-35b-a3b:latest",
        "qwen3.8:27b-dflash2-nvfp4-64k",
    }
)
# The diagnostician pilot's 9B reviewer. It is a separate identity, accepted
# only for pilot full-arm attempts; calibration nights keep APPROVED_MODELS.
PILOT_REVIEWER_MODELS = frozenset({"qwen3.5:9b-nvfp4-64k"})


def _profile_hash(model, digest):
    payload = json.dumps(
        {
            "instructions_sha256": hashlib.sha256(REVIEWER_INSTRUCTIONS.encode()).hexdigest(),
            "model": model,
            "digest": digest,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


class OllamaReviewer:
    """One fresh, non-streaming chat request per reviewer fixture or round."""

    transport = "ollama-reviewer-http"

    def __init__(self, endpoint, model, model_digest, *, timeout=MAX_REQUEST_SECONDS):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.port is None
            or not 1024 <= parsed.port <= 65535
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("reviewer endpoint must be an explicit loopback Ollama URL")
        if (
            model not in APPROVED_MODELS | PILOT_REVIEWER_MODELS
            or not isinstance(model_digest, str)
            or not model_digest
        ):
            raise ValueError("reviewer model must be approved and bound to an inventory digest")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 120:
            raise ValueError("invalid reviewer timeout")
        self.endpoint = f"http://127.0.0.1:{parsed.port}"
        self.port = parsed.port
        self.model, self.model_digest = model, model_digest
        self.timeout = float(timeout)
        self.profile_hash = _profile_hash(model, model_digest)
        self._completed = set()
        self._active = set()
        self._replies = {}

    def _json(self, path, payload=None, *, deadline=None, request_id=None):
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if request_id is not None:
            headers["X-Playground-Request-ID"] = request_id
        remaining = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("reviewer request deadline expired")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=remaining)
        response = None
        try:
            connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
            sock = connection.sock
            remaining = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError("reviewer request deadline expired")
            sock.settimeout(remaining)
            response = connection.getresponse()
            content_length = response.getheader("Content-Length")
            if content_length is not None:
                try:
                    content_length = int(content_length)
                except ValueError as exc:
                    raise ValueError("invalid reviewer response length") from exc
                if content_length < 0 or content_length > MAX_RESPONSE_BYTES:
                    raise ValueError("reviewer response exceeds the byte limit")
            chunks = bytearray()
            while True:
                remaining = (
                    self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
                )
                if remaining <= 0:
                    raise TimeoutError("reviewer request deadline expired")
                sock.settimeout(remaining)
                chunk = response.read1(min(65_536, MAX_RESPONSE_BYTES + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
                if len(chunks) > MAX_RESPONSE_BYTES:
                    raise ValueError("reviewer response exceeds the byte limit")
            if content_length is not None and len(chunks) != content_length:
                raise http.client.IncompleteRead(bytes(chunks), content_length - len(chunks))
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("reviewer request deadline expired")
            status, data = response.status, bytes(chunks)
        finally:
            if response is not None:
                response.close()
            connection.close()
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("reviewer response exceeds the byte limit")
        return status, data

    def _resolve(self, *, deadline=None):
        budget = min(self.timeout, INVENTORY_SECONDS)
        if deadline is not None and deadline > time.monotonic():
            budget = min(budget, deadline - time.monotonic())
        status, data = self._json("/api/tags", deadline=time.monotonic() + budget)
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("invalid Ollama model inventory") from exc
        if status != 200 or not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise ValueError("invalid Ollama model inventory")
        matches = [
            entry
            for entry in payload["models"]
            if isinstance(entry, dict) and entry.get("name") == self.model
        ]
        if len(matches) != 1:
            raise ValueError("approved Ollama reviewer is absent or ambiguous")
        actual_digest = matches[0].get("digest")
        if not isinstance(actual_digest, str) or not actual_digest:
            raise ValueError("Ollama reviewer digest is missing")
        if actual_digest != self.model_digest:
            raise ValueError("Ollama reviewer digest changed")
        return matches[0]["name"], actual_digest

    def identity(self):
        name, digest = self._resolve()
        return _profile_hash(name, digest), ((name, digest),)

    def begin(self, request_id, prompt, cap, deadline, images=()):
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise ValueError("invalid reviewer request id")
        if request_id in self._active or request_id in self._completed:
            raise ValueError("reviewer request id cannot be reused")
        if images:
            self._store(request_id, "invalid_reply", complete=False)
            return
        if not isinstance(prompt, str) or len(prompt.encode()) > MAX_PROMPT_BYTES:
            self._store(request_id, "invalid_reply", complete=False)
            return
        if type(cap) is not int or not 1 <= cap <= 400:
            self._store(request_id, "invalid_reply", complete=False)
            return
        try:
            self._resolve(deadline=deadline)
        except Exception as exc:
            raise Stop("configuration_drift", "setup_failure") from exc
        self._active.add(request_id)
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "keep_alive": 0,
            "options": {"num_predict": cap},
        }
        try:
            status, data = self._json("/api/chat", payload, deadline=deadline, request_id=request_id)
            try:
                result = json.loads(data)
            except (UnicodeDecodeError, RecursionError, ValueError):
                self._store(request_id, "reviewer_invalid_response", complete=True)
                return
            if status != 200:
                self._store(request_id, "reviewer_http_error", complete=True)
            elif isinstance(result, dict) and "error" in result:
                self._store(request_id, "reviewer_model_error", complete=True)
            elif not isinstance(result, dict):
                self._store(request_id, "invalid_reply", complete=True)
            elif result.get("model") != self.model:
                self._store(request_id, "reviewer_model_mismatch", complete=True)
            elif result.get("done") is not True or result.get("done_reason") not in (None, "stop"):
                self._store(request_id, "reviewer_incomplete", complete=True)
            elif type(result.get("eval_count")) is not int or not 1 <= result["eval_count"] <= cap:
                self._store(request_id, "reviewer_invalid_usage", complete=True)
            else:
                message = result.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if (
                    not isinstance(message, dict)
                    or message.get("role") != "assistant"
                    or not isinstance(content, str)
                    or not content.strip()
                ):
                    self._store(request_id, "reviewer_empty_content", complete=True)
                else:
                    self._store(
                        request_id,
                        None,
                        text=content,
                        tokens=result["eval_count"],
                        complete=True,
                    )
        except (TimeoutError, socket.timeout):
            self._store(request_id, "request_timeout", complete=False)
        except (http.client.HTTPException, ConnectionError, ConnectionResetError, BrokenPipeError):
            self._store(request_id, "reviewer_connection_lost", complete=False)
        except OSError:
            self._store(request_id, "reviewer_connection_lost", complete=False)
        except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
            self._store(request_id, "reviewer_invalid_response", complete=False)
        finally:
            self._active.discard(request_id)
            try:
                self._resolve(deadline=deadline)
            except Exception as exc:
                raise Stop("configuration_drift", "setup_failure") from exc

    def _store(self, request_id, problem, *, text="", tokens=None, complete=False):
        self._completed.add(request_id) if complete else None
        self._replies[request_id] = Reply(
            request_id,
            text,
            tokens,
            problem=problem,
            transport_complete=complete,
        )

    def poll(self, request_id):
        return self._replies.pop(request_id, None)

    def cancel(self, request_id):
        # The live worker owns the socket. The parent closes it by killing that
        # worker group; this method only acknowledges already completed requests.
        return request_id not in self._active
