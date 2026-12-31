"""The owner's computer connected to the Host by the Connector's own wire, and Yuki's environment behind a Manager
socket: a stand-in of each that records what reached it. No real computer, container or Manager is used."""

import base64
import hashlib
import json
import os
import socketserver
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.personal.wire4 import Daemon

OUTPUT = "电脑上的输出\n"
NOTE = "电脑上的茶单\n".encode() * 9000  # over one 64 KiB part
SHORT = "电脑上的短笺\n".encode()
ROOM = "环境里的茶单\n".encode()


class Computer(threading.Thread):
    """A Connector: answers each command from its own files, and leaves when a command is to be cancelled."""

    def __init__(self, address, paired, files):
        super().__init__(daemon=True)
        host, port = address.rsplit(":", 1)
        self.wire = Daemon((host, int(port)), paired["token"])
        self.files, self.written, self.commands, self.acks, self.failure = dict(files), {}, [], [], None
        self.wire.send({"type": "hello", "protocol_version": 5, "device_id": paired["device_id"], "instances": [],
                        "device_capabilities": {"computer": {"features": ["scale"]}}})
        self.wire.send({"type": "ping"})
        self.ready = self.wire.receive() == {"type": "pong"}

    def run(self):
        try:
            while (frame := self.wire.receive()) is not None:
                if frame["type"] == "ack":
                    self.acks.append(frame["event_id"])
                    continue
                self.commands.append(frame)
                if frame["action"] == "cancel":
                    break
                self.wire.send({"type": "response", "id": frame["id"], "result": self.answer(frame)})
        except (OSError, ValueError, KeyError) as error:
            self.failure = repr(error)
        finally:
            self.wire.close()

    def answer(self, frame):
        args = frame["arguments"]
        match frame["resource"], frame["action"]:
            case "terminal", "exec":
                # A short command ends, and says so, before its own start has been answered.
                self.wire.send({"type": "terminal_event", "event_id": "ended", "kind": "completed",
                                "run_id": frame["run_id"], "request_id": frame["id"]})
                return {"run_id": frame["run_id"], "admitted": True, "status": "running", "pending": True, "cwd": "/home/me"}
            case "terminal", "read":
                return {"run_id": frame["run_id"], "status": "succeeded", "pending": False, "exit_code": 0,
                        "output": OUTPUT, "next_cursor": len(OUTPUT.encode()), "cwd": "/elsewhere"}
            case "terminal", "status":
                return {"platform": "fixture", "full_access": True}
            case "computer", "click":
                return {"status": "succeeded", "windows": [], "image": {
                    "path": "/captures/shot.png", "media_type": "image/png", "width": 1, "height": 1}}
            case "file", "stat":
                data = self.files[args["path"]]
                return {"transfer_id": args["path"], "version": "v1", "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(), "path": args["path"]}
            case "file", "read":
                part = self.files[args["transfer_id"]][args["offset"]:args["offset"] + 65536]
                return {"data_base64": base64.b64encode(part).decode(), "eof": False}
            case "file", "release":
                return {"released": True}
            case "file", "write":
                held = self.written.setdefault(args["path"], bytearray())
                if args["offset"] != len(held):
                    raise ValueError("a part is out of its place")
                held.extend(base64.b64decode(args["data_base64"]))
                done = {"next_offset": len(held), "pending": not args["final"]}
                if args["final"] and hashlib.sha256(held).hexdigest() == args["sha256"]:
                    done.update(status="succeeded", size=len(held), sha256=args["sha256"], path=args["path"])
                return done
        raise ValueError("unexpected command " + frame["resource"] + "." + frame["action"])


@contextmanager
def environment():
    """The Manager's socket with one file in the environment."""
    seen, written = [], {}

    class Session(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline(262145)
            if not line:
                return
            frame = json.loads(line)
            seen.append(frame)
            args = frame["args"]
            if frame["method"] == "files_read":
                known = args["path"] == "notes/a.txt"
                header = {"size": len(ROOM), "sha256": hashlib.sha256(ROOM).hexdigest(), "name": "a.txt"} if known \
                    else {"error": "invalid_request"}
                self.wfile.write(json.dumps(header).encode() + b"\n" + (ROOM if known else b""))
            elif frame["method"] == "workspace_write":
                self.wfile.write(b'{"ready":true}\n')
                data = self.rfile.read(args["size"])
                written[args["destination"]] = data
                self.wfile.write(json.dumps({"path": args["destination"], "size": len(data),
                                             "sha256": hashlib.sha256(data).hexdigest()}).encode() + b"\n")
            else:
                self.wfile.write(b'{"error":"unknown_method"}\n')

    with tempfile.TemporaryDirectory(prefix="ym-") as folder:
        address = str(Path(folder) / "m")
        with socketserver.ThreadingUnixStreamServer(address, Session) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield address, seen, written
            finally:
                server.shutdown()
                thread.join()


def exercise(ctx, manager, pair, png):
    """`manager` makes the installed plugin's peer, `pair` pairs a Connector device for a person."""
    owner = Owner(ctx, "linked-computer", 63)
    peer = manager(owner, ctx.working / "linked-peer")
    methods = ["terminal_exec", "terminal_read", "terminal_control", "environment_status", "computer_action",
               "workspace_copy", "workspace_media_read"]
    grants = '["tool.call","terminal.work","forget.owner","media.open","media.publish"]'

    def seen_in(wire, ids):
        return {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") in ids}

    with Recorder() as model, environment() as (address, asked, written):
        owner.config(model, "vision_input=true\n", binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, methods, grants=grants))
        with owner.svc.running(environment=dict(os.environ, YUKI_ENV_MANAGER_SOCKET=address)):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            paired = pair(owner, owner.actor)
            mine = paired["device_id"]
            computer = Computer(owner.svc.address, paired, {"C:/a.txt": NOTE, "C:/short.txt": SHORT, "/captures/shot.png": png})
            ctx.check("the owner's Connector is connected to the Host", computer.ready)
            computer.start()
            event = owner.human("用我的电脑")
            _, answer = owner.wire(model)
            calls = [
                call("run", "run_command", {"command": "cat a.txt", "device": mine}),
                call("state", "get_environment", {"device": mine}),
                call("view", "view_file", {"path": "C:/short.txt", "device": mine}),
                call("home", "copy_file", {"path": "C:/a.txt", "device": mine, "destination": "b.txt"}),
                call("away", "copy_file", {"path": "notes/a.txt", "destination": "D:/a.txt", "to_device": mine}),
                call("click", "computer", {"action": "click", "x": 1, "y": 1, "device": mine}),
                call("zoom", "computer", {"action": "zoom", "region": [0, 0, 1, 1], "device": mine}),
                call("paste", "computer", {"action": "paste", "text": "x", "device": mine}),
                call("snapshot", "computer", {"action": "snapshot"}),
                call("room", "view_file", {"path": "notes/a.txt"}),
                call("absent", "view_file", {"path": "notes/none.txt"}),
            ]
            reply(answer, calls=calls)
            wire, answer = owner.wire(model, timeout=30)
            seen = seen_in(wire, {c["id"] for c in calls})
            ctx.write("linked-computer-results.json", {"results": seen, "failure": computer.failure})
            ctx.equal("the connected computer answered every command it was sent", computer.failure, None)
            ctx.equal("no call for a connected computer reaches the plugin", list(peer.folder.glob("call-*.json")), [])
            sent = {(c["resource"], c["action"]): c for c in computer.commands}
            started = sent["terminal", "exec"]
            handles = owner.rows("SELECT c.handle,c.state FROM host_calls c JOIN operations o ON o.namespace=c.execution"
                                 " AND o.operation_id=c.operation WHERE o.target='run_command'")
            ctx.equal("a command goes to the computer once, under its original call",
                      ([(c["id"], c["run_id"]) for c in computer.commands if c["action"] == "exec"], started["arguments"]),
                      ([(handles[0][0], handles[0][0])], {"command": "cat a.txt"}))
            ctx.equal("its call is confirmed", handles[0][1], "confirmed")
            ctx.equal("the first result carries the command's real output and end",
                      {k: seen["run"].get(k) for k in ("id", "status", "exit_code", "output", "cwd")},
                      {"id": started["run_id"], "status": "succeeded", "exit_code": 0, "output": OUTPUT, "cwd": "/home/me"})
            owner.until(lambda: computer.acks)
            ctx.equal("a command that ended before its call settled is acknowledged on the same connection",
                      (computer.acks, computer.is_alive()), (["ended"], True))
            ctx.equal("the computer's state is its own", (seen["state"]["device_id"], seen["state"]["platform"]),
                      (mine, "fixture"))
            ctx.equal("a file on the computer is viewed", (seen["view"].get("text"), seen["view"].get("sha256")),
                      (SHORT.decode(), hashlib.sha256(SHORT).hexdigest()))
            ctx.equal("a file of the computer is copied into the environment byte for byte",
                      (written.get("b.txt"), seen["home"].get("sha256")), (NOTE, hashlib.sha256(NOTE).hexdigest()))
            ctx.equal("a file of the environment is copied to the computer byte for byte",
                      (bytes(computer.written.get("D:/a.txt", b"")), seen["away"].get("sha256")),
                      (ROOM, hashlib.sha256(ROOM).hexdigest()))
            shown = [part["image_url"]["url"] for m in wire["messages"] if isinstance(m.get("content"), list)
                     for part in m["content"] if part.get("type") == "image_url"]
            ctx.equal("the picture of the computer's screen is shown to the model",
                      (shown, seen["click"].get("ok") is not False),
                      (["data:image/png;base64," + base64.b64encode(png).decode()], True))
            ctx.equal("a screen action sends the picture's limits and never the requester",
                      sorted(sent["computer", "click"]["arguments"]), ["max_dimension", "max_pixels", "owner", "x", "y"])
            ctx.equal("what the computer or the person may not do is refused before it is sent",
                      {k: seen[k].get("error") for k in ("zoom", "paste", "snapshot")},
                      {"zoom": "device_not_supported", "paste": "device_not_supported", "snapshot": "permission_denied"})
            ctx.equal("only the click reached the computer's screen",
                      [c["action"] for c in computer.commands if c["resource"] == "computer"], ["click"])
            ctx.equal("a file of the environment is viewed through its Manager",
                      (seen["room"].get("text"), seen["absent"].get("ok")), (ROOM.decode(), False))

            reply(answer, calls=[call("shot", "computer", {"action": "screenshot"})])
            frame = peer.take()
            work = owner.rows("SELECT x.work_id FROM executions x JOIN host_calls c ON c.execution=x.id WHERE c.handle=?",
                              frame["params"]["handle"])[0][0]
            ctx.equal("the environment's screen is asked with its Work and the picture's limits", frame["params"]["arguments"],
                      {"action": "screenshot", "owner": work, "max_dimension": 1568, "max_pixels": 1150000})
            peer.answer(frame, {"windows": []})
            _, answer = owner.wire(model)

            later = [call("again", "read_command", {"id": started["run_id"], "cursor": "0"}),
                     call("cancel", "control_command", {"id": started["run_id"], "action": "cancel"})]
            reply(answer, calls=later)
            wire, answer = owner.wire(model, timeout=30)
            seen.update(seen_in(wire, {c["id"] for c in later}))
            ctx.equal("a command on the computer is read there", seen["again"].get("output"), OUTPUT)
            ctx.equal("a control whose answer was lost is unknown and was sent once",
                      (seen["cancel"].get("status"), [c["action"] for c in computer.commands].count("cancel")), ("unknown", 1))
            reply(answer, calls=[call("gone", "run_command", {"command": "true", "device": mine})])
            wire, answer = owner.wire(model, timeout=30)
            seen.update(seen_in(wire, {"gone"}))
            ctx.equal("a command for a computer that left is not executed",
                      (seen["gone"].get("ok"), seen["gone"].get("error")), (False, "not_supported"))
            reply(answer, "done")
            owner.finished(event)
            computer.join(timeout=5)
    return {"results": seen, "commands": [(c["resource"], c["action"]) for c in computer.commands],
            "environment": [f["method"] for f in asked]}
