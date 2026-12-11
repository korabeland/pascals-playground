"""A loopback stand-in for the local model server: fixed text, no model, no network.

It speaks the small OpenAI-style subset Hermes uses for a custom provider
(`/v1/chat/completions`, streamed or not). Daytime checks and tests point the
private gateway at it so no model is loaded.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKENS = 3


class ModelStub:
    def __init__(self, text="stub reply"):
        self.text = text
        self.requests = []  # (method, path) for every request served
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, data, kind="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                stub.requests.append(("GET", self.path))
                self.reply(json.dumps({"object": "list", "data": []}).encode())

            def do_POST(self):
                stub.requests.append(("POST", self.path))
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                base = {"id": "stub", "created": 1, "model": body.get("model", "stub")}
                usage = {"prompt_tokens": 1, "completion_tokens": TOKENS, "total_tokens": TOKENS + 1}
                if not body.get("stream"):
                    message = {"role": "assistant", "content": stub.text}
                    choice = {"index": 0, "message": message, "finish_reason": "stop"}
                    return self.reply(
                        json.dumps(
                            {**base, "object": "chat.completion", "choices": [choice], "usage": usage}
                        ).encode()
                    )
                chunk = {**base, "object": "chat.completion.chunk"}
                events = [
                    {
                        **chunk,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": stub.text},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        **chunk,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": usage,
                    },
                ]
                lines = [f"data: {json.dumps(event)}\n\n" for event in events] + ["data: [DONE]\n\n"]
                self.reply("".join(lines).encode(), "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.endpoint = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
