"""Real loopback recorder and assertions with explicit rejected child runs."""

import datetime
import http.client
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer


class CaseFailure(AssertionError):
    pass


def apart(actual, expected, place=""):
    """Where two values first differ, with a little of both."""
    if isinstance(actual, dict) and isinstance(expected, dict) and actual.keys() == expected.keys():
        for key in actual:
            if actual[key] != expected[key]:
                return apart(actual[key], expected[key], f"{place}.{key}")
    if isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple)) and len(actual) == len(expected):
        for number, (one, other) in enumerate(zip(actual, expected)):
            if one != other:
                return apart(one, other, f"{place}[{number}]")
    start = 0
    if isinstance(actual, str) and isinstance(expected, str):
        shorter = min(len(actual), len(expected))
        start = next((n for n in range(shorter) if actual[n] != expected[n]), shorter)
        place += f"@{start}"
    else:
        actual, expected = repr(actual), repr(expected)
    begin = max(0, start - 100)
    return {"place": place, "actual": actual[begin:start + 600], "expected": expected[begin:start + 600]}


class Context:
    def __init__(self, root, output, lock, fault=None):
        self.root = root
        self.output = output
        self.seed = lock["seed"]
        self.clock_origin = lock["clock"]
        self.fault = fault
        self.assertions = []
        self._poll = threading.local()  # this thread's open poll: what it recorded so far
        self.upstream = {}

    def check(self, name, condition):
        poll = getattr(self._poll, "recorded", None)
        (poll if poll is not None and condition else self.assertions).append({"name": name, "passed": bool(condition)})
        if not condition:
            raise CaseFailure(name)

    def poll(self, condition):
        """condition(), once, for a case waiting until it holds. A wait polls as often as the run needs, so
        what a poll passes records only when that poll finds the condition holding; a failed check records
        at once. Another thread's checks are not the poll's."""
        outer = getattr(self._poll, "recorded", None)
        self._poll.recorded = recorded = []
        held = None
        try:
            held = condition()
        finally:
            self._poll.recorded = outer
            if held:
                (self.assertions if outer is None else outer).extend(recorded)
        return held

    def equal(self, name, actual, expected):
        if actual != expected:
            self.write("difference.json", {"name": name, **apart(actual, expected)})
        self.check(name, actual == expected)

    def witness(self, node, *names):
        """Name the assertions of this run that establish the behaviour of one upstream pytest node, by its
        full nodeid with parameters. ci/upstream_nodes.py finds the T number, so none is written here."""
        failed = {a["name"] for a in self.assertions if not a["passed"]}
        passed = {a["name"] for a in self.assertions} - failed
        absent = [name for name in names if name not in passed]
        if not names or absent or len(set(names)) != len(names) or node in self.upstream:
            raise CaseFailure(f"no fresh passing assertion for {node}: {absent}")
        self.upstream[node] = list(names)

    def rejects(self, name, exception, operation):
        try:
            operation()
        except exception:
            self.check(name, True)
        else:
            self.check(name, False)

    def write(self, name, value):
        path = self.output / name
        if not path.resolve().is_relative_to(self.output.resolve()):
            raise ValueError("artifact path escapes output")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def rejected_run(self, card, fault):
        out = self.output / ("fault-" + fault)
        process = subprocess.run(
            [sys.executable, str(self.root / "ci/check.py"), card,
             "--out", str(out), "--fault", fault],
            capture_output=True, timeout=20,
        )
        self.check(f"{fault} rejected by runner", process.returncode != 0)
        return json.loads((out / "manifest.json").read_text(encoding="utf-8"))


class LoopbackRecorder:
    def __init__(self, clock_origin):
        self.observations = []
        self.barriers = []
        self.clock = datetime.datetime.fromisoformat(clock_origin.replace("Z", "+00:00"))

    def __enter__(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers["Content-Length"])
                request = json.loads(self.rfile.read(size))
                index = len(owner.observations)
                response = {"accepted": request["event_id"]}
                owner.observations.append({
                    "ordinal": index,
                    "virtual_time": (owner.clock + datetime.timedelta(seconds=index)).isoformat(),
                    "method": "POST", "path": self.path,
                    "request": request, "response": response,
                })
                owner.barriers.append(f"recorded:{index}")
                body = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                owner.barriers.append(f"ack:{index}")
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        class LiteralLoopbackServer(ThreadingHTTPServer):
            def server_bind(self):
                # HTTPServer otherwise performs an unnecessary reverse-DNS lookup.
                TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address

        self.server = LiteralLoopbackServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def post(self, event):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request("POST", "/events", json.dumps(event),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise CaseFailure("unexpected HTTP status")
            return json.loads(response.read())
        finally:
            connection.close()

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
