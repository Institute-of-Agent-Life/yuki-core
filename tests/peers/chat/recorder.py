"""Loopback Chat Completions. Exposes the exact serialized request and explicit transport faults."""

import hashlib
import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Recorder:
    def __init__(self, path="/v1/chat/completions", binding_status=200, patience=25):
        # patience: seconds a request may wait for the case to answer it.
        self.path = path
        self.wires = queue.Queue()
        self.deliveries = []
        self.before_binding_reply = None
        # A case may answer a binding call itself: binding_reply(call) returns the body.
        self.binding_reply = None
        self.header_shapes = []
        # Whose request each one says it is, in order: x-session-id, or None.
        self.sessions = []
        # The digest of the key each one brought, in order, whichever header its protocol keeps it in.
        self.key_digests = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                recorder.header_shapes.append({
                    "version": self.headers.get("anthropic-version"),
                    "api_key": "x-api-key" in self.headers,
                    "bearer": "Authorization" in self.headers,
                })
                if "x-goog-api-key" in self.headers:
                    recorder.header_shapes[-1]["google_key"] = True
                if "x-client-label" in self.headers:
                    recorder.header_shapes[-1]["client_label"] = self.headers["x-client-label"]
                recorder.sessions.append(self.headers.get("x-session-id"))
                key = (self.headers.get("x-api-key") or self.headers.get("x-goog-api-key")
                       or (self.headers.get("Authorization") or "").removeprefix("Bearer "))
                recorder.key_digests.append(hashlib.sha256(key.encode()).hexdigest())
                status, told = 200, {}
                if self.path == "/binding":
                    status = binding_status
                    call = json.loads(raw)
                    recorder.deliveries.append(call)
                    if recorder.before_binding_reply is not None:
                        recorder.before_binding_reply(call)
                    body, missing = (
                        recorder.binding_reply(call)
                        if recorder.binding_reply is not None
                        else {
                            "accepted": call["operation"],
                            "sequence": len(recorder.deliveries),
                        },
                        0,
                    )
                else:
                    answer = queue.Queue()
                    recorder.wires.put((self.path, raw, answer))
                    result = answer.get(timeout=patience)
                    if result is None:  # read whole, then dropped before any status line
                        self.close_connection = True
                        return
                    body, missing = result[:2]
                    if len(result) > 2: status = result[2]
                    if len(result) > 3: told = result[3]
                raw = (
                    body
                    if isinstance(body, bytes)
                    else json.dumps(body, ensure_ascii=False).encode()
                )
                self.send_response(status)
                self.send_header(
                    "Content-Type",
                    "text/event-stream"
                    if isinstance(body, bytes)
                    else "application/json",
                )
                for name, value in told.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw) + missing))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    @property
    def url(self):
        return "http://127.0.0.1:" + str(self.server.server_port) + self.path

    def receive(self, timeout=12):
        path, raw, q = self.wires.get(timeout=timeout)
        assert path == self.path
        return raw.decode(), q
