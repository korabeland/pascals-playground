"""One local model at a time for the diagnostician pilot.

The 27B builder and the 9B reviewer do not fit in memory together with safe
headroom, so they take turns. Before each reviewer request the builder is
unloaded and its absence from Ollama's loaded-model list is confirmed. After
the request the reviewer's own unload (it runs with keep_alive 0) is confirmed
and the builder is loaded again. Each step is bounded by the attempt's
remaining shared time; a step that cannot be confirmed raises a setup failure
so the attempt never continues with both models possibly loaded.

This adapter pulls nothing and changes no Ollama setting. Unload and load use
Ollama's documented empty generate request with and without keep_alive 0.
"""

from __future__ import annotations

import http.client
import json
import time
from urllib.parse import urlsplit

from .gates import Stop

UNLOAD_SECONDS = 60
LOAD_SECONDS = 240
POLL_SECONDS = 0.25
MAX_RESPONSE_BYTES = 262_144


class ModelSwap:
    """Keep the reviewer absent for builder calls and swap around reviewer calls."""

    def __init__(
        self,
        endpoint,
        builder_model,
        reviewer_model,
        *,
        unload_seconds=UNLOAD_SECONDS,
        load_seconds=LOAD_SECONDS,
    ):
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
            raise ValueError("model swap endpoint must be an explicit loopback Ollama URL")
        if (
            not isinstance(builder_model, str)
            or not isinstance(reviewer_model, str)
            or not builder_model
            or not reviewer_model
            or builder_model == reviewer_model
        ):
            raise ValueError("model swap needs two different exact model names")
        for value in (unload_seconds, load_seconds):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 600:
                raise ValueError("invalid model swap limit")
        self.port = parsed.port
        self.builder_model, self.reviewer_model = builder_model, reviewer_model
        self.unload_seconds, self.load_seconds = float(unload_seconds), float(load_seconds)

    def _call(self, method, path, payload=None, *, until):
        timeout = until - time.monotonic()
        if timeout <= 0:
            raise TimeoutError("model swap deadline expired")
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if response.status != 200 or len(data) > MAX_RESPONSE_BYTES:
                raise ValueError(f"{path} returned {response.status}")
        finally:
            connection.close()
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError(f"{path} returned an invalid response")
        return value

    def resident(self, model, *, until):
        """Whether Ollama lists this exact model as loaded."""
        models = self._call("GET", "/api/ps", until=min(until, time.monotonic() + 2)).get("models")
        if not isinstance(models, list):
            raise ValueError("/api/ps returned an invalid model list")
        return any(
            isinstance(entry, dict) and model in (entry.get("name"), entry.get("model")) for entry in models
        )

    def ensure_reviewer_absent(self, budget):
        started = time.monotonic()
        until = started + min(budget, self.unload_seconds)
        if self.resident(self.reviewer_model, until=until):
            reply = self._call(
                "POST", "/api/generate", {"model": self.reviewer_model, "keep_alive": 0}, until=until
            )
            if reply.get("done") is not True or not self._wait(self.reviewer_model, False, until):
                raise Stop("reviewer_unload_unconfirmed", "setup_failure")
        return {"reviewer_unload_seconds": time.monotonic() - started}

    def _wait(self, model, present, until):
        while True:
            try:
                if self.resident(model, until=until) is present:
                    return True
            except TimeoutError:
                return False
            if time.monotonic() + POLL_SECONDS >= until:
                return False
            time.sleep(POLL_SECONDS)

    def release_builder(self, budget):
        """Unload the builder before a reviewer request and confirm it left memory."""
        started = time.monotonic()
        until = started + min(budget, self.unload_seconds)
        # The builder must be this Ollama's loaded model. Otherwise it may be
        # served somewhere else, and loading the reviewer could hold both.
        if not self.resident(self.builder_model, until=until):
            raise Stop("builder_residency_unproven", "setup_failure")
        reply = self._call(
            "POST", "/api/generate", {"model": self.builder_model, "keep_alive": 0}, until=until
        )
        if reply.get("done") is not True or not self._wait(self.builder_model, False, until):
            raise Stop("builder_unload_unconfirmed", "setup_failure")
        return {"builder_resident_before_unload": True, "builder_unload_seconds": time.monotonic() - started}

    def confirm_reviewer_released(self, budget):
        """The reviewer runs with keep_alive 0; confirm Ollama no longer holds it."""
        started = time.monotonic()
        until = started + min(budget, self.unload_seconds)
        if not self._wait(self.reviewer_model, False, until):
            raise Stop("reviewer_unload_unconfirmed", "setup_failure")
        return {"reviewer_unload_seconds": time.monotonic() - started}

    def reload_builder(self, budget):
        """Load the builder again for its repair round and confirm it is resident."""
        started = time.monotonic()
        until = started + min(budget, self.load_seconds)
        reply = self._call("POST", "/api/generate", {"model": self.builder_model}, until=until)
        if reply.get("done") is not True or not self._wait(self.builder_model, True, until):
            raise Stop("builder_reload_failed", "setup_failure")
        return {"builder_reload_seconds": time.monotonic() - started}
