"""A Hermes gateway that one pilot arm owns, serving only the Runs API.

The arm starts it after admission and stops it on every exit path. It shares
nothing with Pascal's own gateway: its own Hermes home staged from the frozen
profile, its own code copy without a project `.env`, its own HOME, XDG and lock
folders, its own loopback port and fresh key, and a kernel network profile that
allows only the local model server. No `~/.hermes` file or launchd unit is read
or changed.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

PASCAL_PORT = 8642  # Pascal's own gateway; never used or contacted here.
GUARD = Path(__file__).with_name("gateway_guard.py")
# Directories and root-level modules the gateway imports. Anything else in the
# checkout (a project .env, deployment files, tests, apps) is never copied.
CODE_DIRS = (
    "acp_adapter", "agent", "assets", "cron", "gateway", "hermes_cli", "locales",
    "native", "plugin-catalog", "plugins", "providers", "tools", "tui_gateway",
)  # fmt: skip
SKIPPED = ("__pycache__", ".git", "node_modules")
READY_SECONDS = 60
STOP_GRACE = 5
MAX_SOCKET_PATH = 100  # AF_UNIX paths are limited to 104 bytes on macOS.
RUN_STATUS_DB = "runs_idempotency.db"  # Hermes's durable run-status store, in its home
EVIDENCE_LOG_BYTES = 262144  # newest part of the gateway log that is kept
EVIDENCE_STATUS_BYTES = 262144
EVIDENCE_TEXT_CHARS = 4096
EVIDENCE_RUNS = 20
SECRET_NAME = re.compile(r"api[_-]?key|secret|password|authorization|credential|(^|_)token$", re.I)


class PrivateGatewayError(RuntimeError):
    pass


@dataclass(frozen=True)
class HermesRuntime:
    """An installed Hermes checkout with its own virtual environment."""

    checkout: Path

    def __post_init__(self):
        object.__setattr__(self, "checkout", Path(self.checkout).resolve(strict=True))
        if not os.access(self.python, os.X_OK):
            raise PrivateGatewayError("Hermes checkout has no venv/bin/python")

    @property
    def python(self):
        return self.checkout / "venv/bin/python"

    command = ("-m", "hermes_cli.main", "gateway", "run", "--external-supervisor")

    def readable(self):
        """The virtual environment and the Python install it points to (named in its pyvenv.cfg)."""
        folders = [self.checkout / "venv"]
        config = self.checkout / "venv/pyvenv.cfg"
        if config.is_file():
            for line in config.read_text().splitlines():
                name, _, value = line.partition("=")
                if name.strip() == "home" and value.strip():
                    prefix = Path(
                        value.strip()
                    ).parent  # may be a link; Python reads the link, then its target
                    folders += [prefix, prefix.resolve()]
        return tuple(folders)


def stage_code_root(checkout, destination):
    """Copy the gateway's Python code into a new folder; return a hash of what was copied.

    Only regular files are copied. The result must hold no `.env*` file, so the
    gateway's project-level credential file cannot exist in the new code root.
    """
    checkout, destination = Path(checkout), Path(destination)
    entries = [checkout / name for name in CODE_DIRS if (checkout / name).is_dir()]
    entries += sorted(p for p in checkout.glob("*.py") if p.is_file() and not p.is_symlink())
    digest = hashlib.sha256()
    for entry in entries:
        sources = [entry] if entry.is_file() else sorted(entry.rglob("*"))
        for source in sources:
            relative = source.relative_to(checkout)
            if source.is_symlink() or not source.is_file() or any(p in SKIPPED for p in relative.parts):
                continue
            if source.name.startswith(".env") or source.suffix == ".pyc":
                continue
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            digest.update(relative.as_posix().encode() + b"\0" + hashlib.sha256(source.read_bytes()).digest())
    if not (destination / "hermes_cli/main.py").is_file():
        raise PrivateGatewayError("Hermes checkout has no hermes_cli/main.py")
    return digest.hexdigest()


def runtime_config(profile, model_port):
    """The gateway's config: the frozen profile's allowed settings, no tools, local model only."""
    model = profile.config["model"]
    return {
        "model": {
            "default": model["default"],
            "provider": model["provider"],
            "context_length": model["context_length"],
            "base_url": f"http://127.0.0.1:{model_port}/v1",
            "api_key": "local",
        },
        "platform_toolsets": {"api_server": []},
        "toolsets": [],
        "mcp_servers": {},
        "fallback_providers": [],
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "skills": {"external_dirs": [], "inline_shell": False, "template_vars": False},
        "delegation": {"inherit_mcp_toolsets": False, "orchestrator_enabled": False},
        "prefill_messages_file": "",
        "curator": {"enabled": False},
        "compression": {"enabled": False},
        "model_catalog": {"enabled": False},
        # Hermes otherwise sends a second, background chat request per run to name the session. It
        # could reach Ollama after the arm has unloaded the builder for the 9B reviewer.
        "auxiliary": {"title_generation": {"enabled": False}},
    }


def sandbox_profile(root, port, model_port, hidden=(), visible=()):
    """Kernel rules: serve our one port, reach the model server, nothing else; hide `hidden` folders.

    `visible` folders inside a hidden one (the Python runtime) stay readable, and
    their parent folders may be looked up (not listed or read) so Python can find them.
    """
    hide = "".join(f"(deny file-read* file-write* (subpath {json.dumps(str(p))}))\n" for p in hidden)
    show = "".join(
        f"(allow file-read* (literal {json.dumps(str(p))}) (subpath {json.dumps(str(p))}))\n" for p in visible
    )
    parents = {a for p in visible for a in Path(p).parents if a != Path("/")}
    show += "".join(f"(allow file-read-metadata (literal {json.dumps(str(a))}))\n" for a in sorted(parents))
    return f"""(version 1)
(allow default)
(deny network*)
(allow network-bind (local ip "localhost:{port}"))
(allow network-inbound (local ip "localhost:{port}"))
(allow network-outbound (remote ip "localhost:{model_port}"))
(allow network* (local unix-socket (subpath {json.dumps(str(root))})))
(allow network-outbound (remote unix-socket (subpath {json.dumps(str(root))})))
{hide}{show}"""


def free_port(avoid):
    for _ in range(50):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in avoid and port != PASCAL_PORT:
            return port
    raise PrivateGatewayError("no free loopback port")


def port_closed(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    except OSError:
        return True
    return False


def process_tree(pid):
    """(process count, resident MiB) for pid and its descendants, from ps."""
    out = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,rss="], capture_output=True, text=True, timeout=5
    ).stdout
    rows = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 3 and all(f.isdigit() for f in fields):
            rows[int(fields[0])] = (int(fields[1]), int(fields[2]))
    tree, grew = {pid}, True
    while grew:
        grew = False
        for child, (parent, _) in rows.items():
            if parent in tree and child not in tree:
                tree.add(child)
                grew = True
    members = [p for p in tree if p in rows]
    return len(members), sum(rows[p][1] for p in members) / 1024


class PrivateGateway:
    """prepare() stages files, start() launches, stop() reaps and proves release."""

    def __init__(self, runtime, profile, *, model_endpoint, lease_seconds):
        model = urlsplit(model_endpoint)
        if (
            model.scheme != "http"
            or model.hostname != "127.0.0.1"
            or not model.port
            or model.port == PASCAL_PORT
        ):
            raise ValueError("the private gateway may use only a loopback model server")
        self.runtime, self.profile, self.model_port = runtime, profile, model.port
        self.lease_seconds = lease_seconds
        self.port = free_port({model.port})
        self.api_key = secrets.token_hex(32)
        self.endpoint = f"http://127.0.0.1:{self.port}/p/playground"
        self.root = self.guard = self.pid = None
        self.code_sha256 = None
        self.last_event = {}
        self.evidence_folder = self.evidence_runs = None
        self.evidence = None  # what the last stop() saved, or why it saved nothing

    def prepare(self):
        """Stage the code root and Hermes home in a new private folder. Starts nothing."""
        if self.root is not None:
            raise PrivateGatewayError("already prepared")
        self.root = Path(tempfile.mkdtemp(prefix="pg-")).resolve()
        if len(str(self.root / "hermes/gateway.sock")) > MAX_SOCKET_PATH:
            raise PrivateGatewayError("temporary folder path is too long for the gateway socket")
        for name in ("home", "locks", "tmp", "skills", "xdg/config", "xdg/data", "xdg/cache", "xdg/state"):
            (self.root / name).mkdir(parents=True)
        self.code_sha256 = stage_code_root(self.runtime.checkout, self.root / "code")
        config = json.dumps(runtime_config(self.profile, self.model_port))
        home = self.root / "hermes/profiles/playground"
        (home / "skills/playground-safety").mkdir(parents=True)
        for relative in ("SOUL.md", "skills/playground-safety/SKILL.md"):
            shutil.copyfile(self.profile.root / relative, home / relative)
        (home / "config.yaml").write_text(config)
        (self.root / "hermes/config.yaml").write_text(config)
        env_file = home / ".env"  # the key Hermes checks for requests under /p/playground
        env_file.write_text(f"API_SERVER_KEY={self.api_key}\n")
        env_file.chmod(0o600)
        live_hermes = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hermes"  # Pascal's home: never readable here
        profile = sandbox_profile(
            self.root, self.port, self.model_port, hidden=(live_hermes,), visible=self.runtime.readable()
        )
        (self.root / "gateway.sb").write_text(profile)
        return self.code_sha256

    def environment(self):
        """The only variables the gateway sees. No inherited credentials, proxies or Hermes paths."""
        root = self.root
        return {
            "PATH": "/usr/bin:/bin",
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "XDG_CONFIG_HOME": str(root / "xdg/config"),
            "XDG_DATA_HOME": str(root / "xdg/data"),
            "XDG_CACHE_HOME": str(root / "xdg/cache"),
            "XDG_STATE_HOME": str(root / "xdg/state"),
            "LANG": "en_US.UTF-8",
            "HERMES_HOME": str(root / "hermes"),
            "HERMES_GATEWAY_LOCK_DIR": str(root / "locks"),
            "HERMES_BUNDLED_SKILLS": str(root / "skills"),
            "GATEWAY_MULTIPLEX_PROFILES": "0",
            "API_SERVER_ENABLED": "true",
            "API_SERVER_HOST": "127.0.0.1",
            "API_SERVER_PORT": str(self.port),
            "API_SERVER_KEY": secrets.token_hex(32),  # the default profile's key; never shared
            "PYTHONPATH": str(root / "code"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        }

    def start(self):
        """Launch behind the guard and wait for an authenticated, Runs-API-only gateway."""
        if self.root is None or self.guard is not None:
            raise PrivateGatewayError("prepare() once before start()")
        command = [
            sys.executable, "-I", str(GUARD),
            "--lease", str(self.lease_seconds), "--grace", str(STOP_GRACE),
            "--log", str(self.root / "gateway.log"), "--remove", str(self.root), "--",
            "/usr/bin/sandbox-exec", "-f", str(self.root / "gateway.sb"),
            str(self.runtime.python), *self.runtime.command,
        ]  # fmt: skip
        self.guard = subprocess.Popen(
            command, env=self.environment(), cwd=self.root, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )  # fmt: skip
        self.last_event = json.loads(self.guard.stdout.readline() or "{}")
        self.pid = self.last_event.get("pid")
        if self.pid is None:
            raise PrivateGatewayError("guard did not start the gateway")
        until = time.monotonic() + READY_SECONDS
        while time.monotonic() < until:
            if self.guard.poll() is not None:
                raise PrivateGatewayError(f"gateway exited during startup: {self.log_tail()}")
            try:
                self._check_ready()
                return
            except (OSError, ValueError, http.client.HTTPException):
                time.sleep(0.25)
        raise PrivateGatewayError(f"gateway not ready in {READY_SECONDS} seconds: {self.log_tail()}")

    def _check_ready(self):
        """Raise ValueError while not ready yet; PrivateGatewayError if chat adapters are present."""
        for path in ("capabilities", "toolsets", "skills"):  # the client's first three calls, warmed up
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                connection.request(
                    "GET", f"/p/playground/v1/{path}", headers={"Authorization": "Bearer " + self.api_key}
                )
                response = connection.getresponse()
                response.read()
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
            finally:
                connection.close()
        platforms = json.loads((self.root / "hermes/gateway_state.json").read_text()).get("platforms", {})
        if set(platforms) - {"api_server"}:
            raise PrivateGatewayError(f"gateway connected more than the Runs API: {sorted(platforms)}")
        api = platforms.get("api_server", {})
        if api.get("state") != "connected" or api.get("listener_base") != f"http://127.0.0.1:{self.port}":
            raise ValueError("Runs API not connected on the private port yet")

    def memory(self):
        """(process count, resident MiB) of the gateway's whole process tree right now."""
        return process_tree(self.pid)

    def _group_alive(self):
        try:
            os.killpg(self.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def _kill_group(self):
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        time.sleep(0.2)

    def log_tail(self, size=1500):
        try:
            text = (self.root / "gateway.log").read_text(errors="replace")[-size:]
        except OSError:
            return ""
        return text.replace(self.api_key, "***")

    def keep_evidence(self, folder, run_ids=lambda: ()):
        """Before stop() deletes the private folder, copy the run status and log into `folder`.

        `run_ids` is called then and names the runs this arm owns; with none
        named, every run the arm's own gateway recorded is kept.
        """
        self.evidence_folder, self.evidence_runs = Path(folder), run_ids

    def _redact(self, text):
        text = text.replace(self.api_key, "***")
        text = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1***", text)
        return re.sub(r"(?i)(API_SERVER_KEY\s*[=:]\s*)[^\s\"']+", r"\1***", text)

    def _runs_export(self, run_ids):
        """This arm's run-status rows as plain data. Reads no credential and no request body."""
        homes = [self.root / "hermes", *sorted((self.root / "hermes/profiles").glob("*"))]
        rows = []
        for home in homes:
            path = home / RUN_STATUS_DB
            if not path.is_file():
                continue
            db = sqlite3.connect(path, timeout=2)
            try:
                for run_id, status_json, created, updated in db.execute(
                    "SELECT run_id, status_json, created_at, updated_at FROM run_idempotency ORDER BY created_at"
                ):
                    if run_ids and run_id not in run_ids:
                        continue
                    try:
                        status = json.loads(status_json)
                    except ValueError:
                        status = {"unreadable_status_json": status_json[:EVIDENCE_TEXT_CHARS]}
                    rows.append(
                        {"run_id": run_id, "created_at": created, "updated_at": updated, "status": status}
                    )
            finally:
                db.close()

        def clean(value):
            if isinstance(value, dict):
                return {
                    str(k): "[redacted]" if SECRET_NAME.search(str(k)) else clean(v) for k, v in value.items()
                }
            if isinstance(value, list):
                return [clean(v) for v in value[:100]]
            if isinstance(value, str):
                return self._redact(value)[:EVIDENCE_TEXT_CHARS]
            return value

        return clean(rows[-EVIDENCE_RUNS:])

    def _write_evidence(self, folder, name, data):
        fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def _save_evidence(self):
        """Best effort. Records the outcome in self.evidence; any failure is noted, never raised."""
        if self.evidence_folder is None:
            return
        saved, errors = [], []
        try:
            folder = self.evidence_folder
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(folder, 0o700)
            try:
                runs = self._runs_export(set(self.evidence_runs() or ()))
                data = json.dumps(runs, indent=2, sort_keys=True, default=str).encode() + b"\n"
                if len(data) > EVIDENCE_STATUS_BYTES:
                    raise ValueError(f"run status export is {len(data)} bytes")
                self._write_evidence(folder, "gateway-run-status.json", data)
                saved.append("gateway-run-status.json")
            except Exception as exc:
                errors.append(f"run status: {type(exc).__name__}: {exc}")
            try:
                with open(self.root / "gateway.log", "rb") as log:
                    size = log.seek(0, os.SEEK_END)
                    log.seek(max(0, size - EVIDENCE_LOG_BYTES))
                    text = log.read(EVIDENCE_LOG_BYTES).decode(errors="replace")
                self._write_evidence(folder, "gateway.log", self._redact(text).encode())
                saved.append("gateway.log")
            except Exception as exc:
                errors.append(f"log: {type(exc).__name__}: {exc}")
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        self.evidence = {"folder": str(self.evidence_folder), "saved": saved, "errors": errors}

    def stop(self):
        """Reap the tree, prove the port closed, delete the private folder. Idempotent.

        Returns {"released": bool, "reason": str, "leftover": [pids], "port_closed": bool}.
        """
        if self.root is None:
            return {"released": True, "reason": "never_started", "leftover": [], "port_closed": True}
        reason, leftover = "never_started", []
        if self.guard is not None:
            try:
                self.guard.stdin.write("stop\n")
                self.guard.stdin.flush()
            except OSError:
                pass  # the guard already saw the arm close or the gateway exit
            try:
                lines = self.guard.communicate(timeout=STOP_GRACE + 10)[0].splitlines()
            except subprocess.TimeoutExpired:
                self.guard.kill()
                self._kill_group()
                lines = []
            done = [json.loads(line) for line in lines if '"done"' in line]
            if done:
                reason, leftover = done[-1]["reason"], done[-1]["leftover"]
            else:
                reason, leftover = "guard_silent", [self.pid] if self._group_alive() else []
            self.guard = None
        closed = port_closed(self.port)
        released = closed and not leftover
        if released:
            self._save_evidence()  # only after release is proven; never blocks the removal below
            shutil.rmtree(self.root, ignore_errors=True)
            self.root = None
        return {"released": released, "reason": reason, "leftover": leftover, "port_closed": closed}
