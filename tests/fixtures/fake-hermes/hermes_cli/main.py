"""A fake Hermes gateway: only the routes and files the private-gateway supervisor and client use."""

import json
import os
import sqlite3
import subprocess
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

home = Path(os.environ["HERMES_HOME"])
profile = home / "profiles/playground"
key = (profile / ".env").read_text().strip().split("=", 1)[1]
model = json.loads((profile / "config.yaml").read_text())["model"]["default"]
code_root = Path(__file__).resolve().parents[1]
options = {}
for path in (
    Path(__file__).parent / "fake.json",
    home / "fake.json",
):  # test switches, read from either place
    options.update(json.loads(path.read_text()) if path.exists() else {})
if options.get("startup_exit"):
    sys.exit(options["startup_exit"])
log_path = home / "logs/gateway.log"
profile_log_path = profile / "logs/gateway.log"
for path in (log_path, profile_log_path):
    path.parent.mkdir(parents=True, exist_ok=True)
log_path.write_text("INFO api_server: listener started\n")
port = int(os.environ["API_SERVER_PORT"])
# Like Hermes's durable run-status store: only run ids and public status, never a request body or a key.
runs_db = sqlite3.connect(home / "runs_idempotency.db", check_same_thread=False)
runs_db.execute("PRAGMA journal_mode=WAL")
runs_db.execute(
    "CREATE TABLE IF NOT EXISTS run_idempotency (scope TEXT NOT NULL, idempotency_key TEXT NOT NULL,"
    " fingerprint TEXT NOT NULL, run_id TEXT NOT NULL, status_json TEXT NOT NULL,"
    " created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (scope, idempotency_key))"
)
if options.get("log_lines"):
    with log_path.open("a") as log:
        log.write(
            "request header Authorization: Bearer "
            + key
            + "x" * options["log_lines"]
            + " "
            + "é" * options["log_lines"]
            + "\n"
        )
(home / "seen.json").write_text(
    json.dumps(
        {"env": dict(os.environ), "argv": sys.argv, "code_root_has_env": (code_root / ".env").exists()}
    )
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, value, code=200):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self, method):
        if self.headers.get("Authorization") != "Bearer " + key:
            return self.send({"error": "bad key"}, 401)
        path = self.path.removeprefix("/p/playground")
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if path == "/v1/capabilities":
            return self.send(
                {
                    "platform": "hermes-agent",
                    "features": dict.fromkeys(("run_submission", "run_status", "run_stop"), True),
                }
            )
        if path == "/v1/toolsets":
            enabled = options.get("toolset_enabled", False)
            return self.send({"data": [{"name": "web", "enabled": enabled, "tools": ["web_search"]}]})
        if path == "/v1/skills":
            return self.send({"data": [{"name": "playground-safety"}]})
        if method == "POST" and path == "/v1/runs":
            with profile_log_path.open("a") as log:
                log.write("INFO run run_1 started\n")
            model_url = json.loads((profile / "config.yaml").read_text())["model"]["base_url"]
            urllib.request.urlopen(
                urllib.request.Request(model_url + "/chat/completions", b"{}"), timeout=5
            ).read()
            failed = {"status": "failed", "error": options["run_error"]} if options.get("run_error") else {}
            status = {"run_id": "run_1", "status": "started", "usage": {"output_tokens": 4}, **failed}
            runs_db.execute(
                "INSERT OR REPLACE INTO run_idempotency VALUES ('scope-"
                + key
                + "','idem','fp','run_1',?,1.0,2.0)",
                (json.dumps(status),),
            )
            runs_db.commit()
            return self.send({"run_id": "run_1", "status": "started"}, 202)
        if method == "POST" and path == "/v1/runs/run_1/stop":
            return self.send({"status": "stopping"})
        if method == "GET" and path == "/v1/runs/run_1":
            row = runs_db.execute(
                "SELECT status_json FROM run_idempotency WHERE run_id = 'run_1' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            current = json.loads(row[0]) if row else {"status": "missing"}
            if current["status"] == "started":
                current.update(status="completed", output="fake reply", usage={"output_tokens": 4})
                runs_db.execute(
                    "UPDATE run_idempotency SET status_json = ? WHERE run_id = 'run_1'",
                    (json.dumps(current),),
                )
                runs_db.commit()
            return self.send({**current, "runtime": {"provider": "custom", "model": model}})
        return self.send({"error": "not found"}, 404)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")


try:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
except OSError:
    print("api_server: port in use", flush=True)
    sys.exit(78)
if options.get("escapee"):  # a descendant that leaves the gateway's process group
    code = "import time; time.sleep(600)"
    escapee = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    (home / "escapee.pid").write_text(str(escapee.pid))
platforms = {"api_server": {"state": "connected", "listener_base": f"http://127.0.0.1:{port}"}}
platforms.update({name: {"state": "connected"} for name in options.get("platforms", [])})
(home / "gateway_state.json").write_text(json.dumps({"platforms": platforms, "pid": os.getpid()}))
server.serve_forever()
