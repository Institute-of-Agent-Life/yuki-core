"""Commands in Yuki's own environment from an ordinary turn and from a Work: who may read one, how its exit reaches
the Work, a person's own secrets, a Host restart and a forget. The Manager is a stand-in that records each frame and
keeps an outbox; no container, shell or real Manager runs."""

import json
import os
import socketserver
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
BOB = "00000000-0000-4000-8000-000000000201"
NAME, VALUE, OTHERS = "DEMO_TOKEN", "synthetic-values-only-a19c", "changed-fixture-285ea"
FINISH = "tests/integration/test_terminal_finish_policy_e2e.py::"
# What upstream's test_terminal_completion_policy submits, and what each becomes.
POLICIES = {
    "ordinary": ({}, "wait"), "tty": ({"tty": True}, "keep"), "long-tty": ({"tty": True, "on_finish": "wait"}, "wait"),
    "keep-pipe": ({"on_finish": "keep"}, "keep"), "close-pipe": ({"on_finish": "close"}, "close"),
    "close-tty": ({"tty": True, "on_finish": "close"}, "close"),
}


class Jobs:
    """The Manager's socket: private commands end at once, the outbox gives an exit until it is acknowledged."""

    def __init__(self):
        self.lock, self.frames, self.outbox, self.sequence = threading.Lock(), [], [], 0
        # What the Manager knows of each original request, how a private command ends, and whether it forgets an exit.
        self.known, self.private, self.forgets = {}, {}, True
        # The name of its store, how it refuses a private command, and what holds its answer to one back.
        self.name, self.refusal, self.held = "only", None, None

    def become(self, name, known=None, outbox=None):
        """Another Manager answers at the same place; what the last one had, to bring it back."""
        with self.lock:
            last = self.name, self.known, self.outbox
            self.name, self.known, self.outbox = name, known or {}, outbox or []
            return last

    def start(self, request, run):
        with self.lock:
            self.known[request] = {"run_id": run, "status": "running", "pending": True}

    def end(self, request, run, status="succeeded", code=0, **facts):
        with self.lock:
            self.sequence += 1
            result = {"run_id": run, "status": status, "pending": False, "exit_code": code, **facts}
            self.known[request] = result
            self.outbox.append((self.sequence, {"run_id": run, "request_id": request, "result": result}))

    def sent(self, method):
        with self.lock:
            return [f for f in self.frames if f["method"] == method]

    def answer(self, frame):
        result = self.reply(frame)
        if self.held and frame["method"] == "terminal_exec_private":
            self.held.wait(30)
        return {**result, "manager": self.name} if self.name else result

    def reply(self, frame):
        args = frame["args"]
        with self.lock:
            self.frames.append(frame)
            match frame["method"]:
                case "manager_identity" if self.name:
                    return {}
                case "terminal_exec_private" if self.refusal:
                    return self.refusal
                case "terminal_exec_private":
                    return {"run_id": "private-" + frame["request_id"], "status": "succeeded", "pending": False,
                            "exit_code": 0, "output": "token [REDACTED]\n", "cursor": 0, "next_cursor": 17, **self.private}
                case "get_code_run_by_request":
                    return self.known.get(args["request_id"], {"error": "unknown_request"})
                case "list_code_completions":
                    events = [(n, e) for n, e in self.outbox if n > args["after"]]
                    return {"events": [e for _, e in events], "has_more": False,
                            "next_cursor": events[-1][0] if events else args["after"]}
                case "ack_code_completion" if not self.forgets:
                    return {"acknowledged": False, "run_id": args["run_id"]}
                case "ack_code_completion" if self.name and args["run_id"] not in [r["run_id"] for r in self.known.values()]:
                    return {"acknowledged": False, "run_id": args["run_id"], "error": "unknown_run"}
                case "ack_code_completion":
                    self.outbox = [(n, e) for n, e in self.outbox if e["run_id"] != args["run_id"]]
                    return {"acknowledged": True, "run_id": args["run_id"]}
                case "terminal_control":
                    return {"run_id": args["run_id"], "status": "cancelled", "pending": False, "exit_code": None}
        return {"error": "unknown_request"}


@contextmanager
def environment():
    jobs = Jobs()

    class Session(socketserver.StreamRequestHandler):
        def handle(self):
            if line := self.rfile.readline(262145):
                self.wfile.write(json.dumps(jobs.answer(json.loads(line))).encode() + b"\n")

    with tempfile.TemporaryDirectory(prefix="ym-") as folder:
        address = str(Path(folder) / "m")
        with socketserver.ThreadingUnixStreamServer(address, Session) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield address, jobs
            finally:
                server.shutdown()
                thread.join()


def exercise(ctx, manager):
    """`manager` makes the installed plugin's peer."""
    owner = Owner(ctx, "turn-commands", 63)
    peer = manager(owner, ctx.working / "turn-peer")
    secrets = owner.svc.data / "command.secrets.json"
    secrets.write_text(json.dumps({owner.actor: {NAME: {"value": VALUE}}, BOB: {"BOBS": {"value": OTHERS}}}))
    secrets.chmod(0o600)

    with Recorder() as model, environment() as (address, jobs):
        env = {**os.environ, "YUKI_ENV_MANAGER_SOCKET": address,
               "MODEL_PROFILES_FILE": str(owner.svc.data / "model_profiles.toml")}
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["terminal_exec", "terminal_read", "terminal_control"],
                                  grants='["tool.call","terminal.work","forget.owner"]'))

        def ask(answer, name, args, key):
            """One tool call and what the model reads back from it, with the queue of its next answer."""
            reply(answer, calls=[call(key, name, args)])
            wire, answer = owner.wire(model, timeout=30)
            return next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == key), answer

        def launch(answer, args, run, key):
            """A command the plugin relays: the Host's scope for it, its bound run and the model's next queue."""
            reply(answer, calls=[call(key, "run_command", {"command": "bounded fixture", **args})])
            frame = peer.take()
            handle = frame["params"]["handle"]
            scope = peer.rpc("terminal.scope", {"handle": handle})["result"]
            jobs.start(handle, run)
            peer.rpc("terminal.bind", {"handle": handle, "request_id": handle, "run_id": run})
            peer.answer(frame, {"run_id": run, "status": "running", "pending": True, "next_cursor": 0})
            wire, answer = owner.wire(model)
            shown = next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == key)
            return handle, scope, shown, answer

        def physical():
            return len(list(peer.folder.glob("call-*.json")))

        def ended(run):
            return owner.rows("SELECT ended,exit_code FROM terminal_work_calls WHERE run=?", run)

        def work_of(handle):
            return owner.rows("SELECT w.status FROM terminal_work_calls t JOIN work_nodes w ON w.id=t.work WHERE t.handle=?",
                              handle)[0][0]

        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            owner.op("person", "create", BOB)
            bob = owner.op("account", "open", "qq", "compact", "201", 1, "--person", BOB, "--start", 1)
            alice = owner.user

            # An ordinary group turn has no Work.
            first = owner.human("在群里跑一条命令", group=GROUP)
            _, answer = owner.wire(model)
            handle, scope, shown, answer = launch(answer, {}, "turn-run", "plain")
            execution = owner.rows("SELECT id FROM executions WHERE source=?", first)[0][0]
            ctx.equal("a command without a Work runs under its original execution",
                      (scope["mode"], scope["execution"], scope["work_id"], scope["request_id"]),
                      ("launch", execution, execution, handle))
            ctx.equal("a command without a Work is bound to none",
                      owner.rows("SELECT work,run,finish FROM terminal_work_calls WHERE handle=?", handle),
                      [(None, "turn-run", "wait")])
            ctx.equal("the model reads the started command", (shown["id"], shown["status"]), ("turn-run", "running"))
            before = physical()
            closed, answer = ask(answer, "run_command", {"command": "interactive", "tty": True, "on_finish": "close"}, "close")
            ctx.equal("on_finish=close without a Work is refused", closed.get("error"), "close_on_finish_requires_work")
            ctx.equal("a refused close starts nothing", (physical(), len(jobs.sent("terminal_exec_private"))), (before, 0))
            reply(answer, "")
            owner.finished(first)

            owner.user = bob
            event = owner.human("看看别人的命令", group=GROUP)
            _, answer = owner.wire(model)
            seen, answer = ask(answer, "control_command", {"id": "turn-run", "action": "cancel"}, "foreign-control")
            ctx.equal("another person cannot control the command", seen.get("error"), "run_not_found")
            ctx.equal("another person's control never reaches the Manager", physical(), before)
            reply(answer, calls=[call("beside", "read_command", {"id": "turn-run"})])
            frame = peer.take()
            scope = peer.rpc("terminal.scope", {"handle": frame["params"]["handle"]})["result"]
            ctx.equal("somebody in the same group may look at it", (scope["mode"], scope["run_id"], scope["launch_request"]),
                      ("read", "turn-run", handle))
            peer.answer(frame, {"run_id": "turn-run", "status": "running", "pending": True})
            _, answer = owner.wire(model)
            borrowed, answer = ask(answer, "run_command", {"command": "true", "secrets": [NAME]}, "borrowed")
            ctx.equal("another person's secret is not found under one's own name", borrowed.get("error"), "secret_missing")
            reply(answer, "")
            owner.finished(event)
            event = owner.human("私下看群里别人的命令")
            _, answer = owner.wire(model)
            before = physical()
            seen, answer = ask(answer, "read_command", {"id": "turn-run"}, "foreign-read")
            ctx.equal("outside that group another person finds no such command", (seen.get("error"), physical()),
                      ("run_not_found", before))
            reply(answer, "")
            owner.finished(event)

            owner.user = alice
            event = owner.human("我的命令怎么样了", group=GROUP)
            _, answer = owner.wire(model)
            reply(answer, calls=[call("later", "read_command", {"id": "turn-run"})])
            frame = peer.take()
            scope = peer.rpc("terminal.scope", {"handle": frame["params"]["handle"]})["result"]
            ctx.equal("a later turn of the same person reads the original run",
                      (scope["mode"], scope["run_id"], scope["launch_request"]), ("read", "turn-run", handle))
            peer.answer(frame, {"run_id": "turn-run", "status": "running", "pending": True, "output": "half"})
            _, answer = owner.wire(model)
            reader = owner.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
            ctx.equal("the later turn depends on the message that started the command",
                      owner.rows("SELECT count(*) FROM main_dependencies WHERE execution=? AND event=?", reader, first), [(1,)])

            # The same person's own message uses their own secret.
            used, answer = ask(answer, "run_command", {"command": 'test -n "$DEMO_TOKEN"', "secrets": [NAME]}, "secret")
            private = jobs.sent("terminal_exec_private")
            ctx.equal("the Manager alone receives the value, beside arguments that only name it",
                      [(f["secret_env"], f["args"]) for f in private],
                      [({NAME: VALUE}, {"command": 'test -n "$DEMO_TOKEN"', "secrets": [NAME]})])
            ctx.equal("the model reads the masked output", (used["status"], used["output"]), ("succeeded", "token [REDACTED]\n"))
            ctx.check("the use is dated", "last_use" in json.loads(secrets.read_text())[owner.actor][NAME])
            missing, answer = ask(answer, "run_command", {"command": "true", "secrets": [NAME, "MISSING"]}, "missing")
            ctx.equal("one missing name stops the command", missing.get("error"), "secret_missing")
            local, answer = ask(answer, "run_command", {"command": "true", "secrets": [NAME], "device": "remote"}, "local")
            ctx.equal("a secret never goes to a computer", local.get("error"), "secret_local_only")
            reply(answer, "")
            owner.finished(event)

            jobs.end(handle, "turn-run", code=3)
            owner.until(lambda: ended("turn-run") == [("succeeded", 3)] and not jobs.outbox)
            time.sleep(0.5)
            ctx.equal("the exit of a command without a Work wakes nobody",
                      (owner.rows("SELECT count(*) FROM work_mail"), model.wires.empty()), ([(0,)], True))
            ctx.witness(FINISH + "test_without_work_only_explicit_close_needs_a_completion_owner",
                        "a command without a Work is bound to none", "the model reads the started command",
                        "on_finish=close without a Work is refused", "a refused close starts nothing")

            # A plugin's turn and a subtask cannot borrow the person.
            entry = owner.rows("SELECT entry_id FROM events WHERE id=?", first)[0][0]
            owner.op("main", "register", "plugin", "tea-plugin", entry)
            turn = owner.op("main", "trigger", "tea-plugin", "once", json.dumps({"text": "插件的回合"}))["execution"]
            _, answer = owner.wire(model)
            plugin, answer = ask(answer, "run_command", {"command": "true", "secrets": [NAME]}, "plugin")
            ctx.equal("a plugin's turn cannot use a person's secret", plugin.get("error"), "secret_owner_required")
            reply(answer, "")
            owner.until(lambda: owner.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", turn))

            event = owner.human("派一个子任务")
            _, answer = owner.wire(model)
            reply(answer, calls=[call("sub", "start_subtask", {"goal": "用密钥看环境"})])
            subtask, asked = None, False

            def settled():
                """Answer whichever of the task and its subtask asks next, until both are done."""
                nonlocal subtask, asked
                if not model.wires.empty():
                    wire, answer = owner.wire(model)
                    told = {m["tool_call_id"]: m["content"] for m in wire["messages"] if m.get("tool_call_id")}
                    if "worker" in told:
                        subtask = json.loads(told["worker"])
                    if "sub" in told or asked:
                        reply(answer, "")
                    else:
                        asked = True
                        reply(answer, calls=[call("worker", "run_command", {"command": "true", "secrets": [NAME]})])
                    return False
                return subtask and not owner.rows("SELECT 1 FROM executions WHERE state IN('pending','running')")
            owner.until(settled)
            ctx.equal("a subtask cannot use its person's secret", subtask.get("error"), "secret_owner_required")
            ctx.equal("no refused command reached the Manager", (len(jobs.sent("terminal_exec_private")), physical()),
                      (1, before + 1))

            # A Work ends: what becomes of its command is the policy it was started with.
            started = {}
            for key, (options, _) in POLICIES.items():
                event = owner.human("任务里的命令 " + key)
                _, answer = owner.wire(model)
                started[key], scope, _, answer = launch(answer, options, "run-" + key, "launch-" + key)
                ctx.check("a private request's command belongs to the Work it was admitted into: " + key,
                          scope["work_id"] != scope["execution"])
                reply(answer, "")
                owner.finished(event)
            for key, (_, policy) in POLICIES.items():
                ctx.equal("the Work waits only for a command it was told to wait for: " + key,
                          work_of(started[key]), "active" if policy == "wait" else "completed")
            closing_runs = sorted("run-" + k for k, (_, p) in POLICIES.items() if p == "close")

            def controls():
                return sorted((f["args"]["run_id"], f["args"]["action"]) for f in jobs.sent("terminal_control"))
            owner.until(lambda: all(ended(run) == [("cancelled", None)] for run in closing_runs))
            time.sleep(2.5)
            ctx.equal("a finished Work closes only the commands that asked for it, once", controls(),
                      [(run, "close") for run in closing_runs])
            for key, (_, policy) in POLICIES.items():
                if policy != "close":
                    jobs.end(started[key], "run-" + key)
            owner.until(lambda: not jobs.outbox and work_of(started["ordinary"]) == work_of(started["long-tty"]) == "completed")
            ctx.check("the waiting Works finish as accepted, without another request", model.wires.empty())
            for key, (_, policy) in POLICIES.items():
                name = "the original receipt is the run's own: " + key
                ctx.equal(name, ended("run-" + key), [("cancelled", None) if policy == "close" else ("succeeded", 0)])
                ctx.witness(FINISH + f"test_terminal_completion_policy[{key}]", name,
                            "the Work waits only for a command it was told to wait for: " + key,
                            "a finished Work closes only the commands that asked for it, once",
                            "the waiting Works finish as accepted, without another request")

            # A Work whose finish waits is cancelled: its command stops with it.
            event = owner.human("这条要取消")
            _, answer = owner.wire(model)
            stopped, scope, _, answer = launch(answer, {}, "run-cancelled", "launch-cancelled")
            reply(answer, "")
            owner.finished(event)
            event = owner.human("取消刚才那个")
            _, answer = owner.wire(model)
            _, answer = ask(answer, "manage_task", {"action": "cancel", "id": scope["work_id"]}, "cancel")
            reply(answer, "")
            owner.finished(event)
            owner.until(lambda: ended("run-cancelled") == [("cancelled", None)])
            ctx.equal("cancelling a Work cancels its running command once",
                      [c for c in controls() if c[0] == "run-cancelled"], [("run-cancelled", "cancel")])

            # The next one ends while the Host is down.
            event = owner.human("等它退出")
            _, answer = owner.wire(model)
            waited, scope, _, answer = launch(answer, {"tty": True, "on_finish": "keep"}, "run-waited", "launch-waited")
            reply(answer, calls=[call("wait", "wait", {"for": [{"run": "run-waited"}]})])
            owner.until(lambda: owner.rows("SELECT state FROM work_waits WHERE work=?", scope["work_id"]) == [("armed",)])

        jobs.end(waited, "run-waited")
        with owner.svc.running(environment=env):
            wire, answer = owner.wire(model, timeout=30)
            ctx.check("after a restart the exit wakes the Work that waits for it",
                      "run:run-waited:succeeded" in json.dumps(wire["messages"], ensure_ascii=False))
            reply(answer, "")
            owner.until(lambda: work_of(waited) == "completed" and not jobs.outbox)
            time.sleep(2.5)
            ctx.equal("it is woken once",
                      (owner.rows("SELECT kind,count(*) FROM work_mail WHERE work=? GROUP BY kind ORDER BY kind", scope["work_id"]),
                       owner.rows("SELECT state FROM work_waits WHERE work=?", scope["work_id"]), model.wires.empty()),
                      ([("sandbox_completion", 1), ("wait_signal", 1)], [("woke",)], True))
            ctx.equal("waiting for a kept command stops nothing", [c for c in controls() if c[0] == "run-waited"], [])
            ctx.witness(FINISH + "test_keep_still_allows_active_wait_for_the_command",
                        "after a restart the exit wakes the Work that waits for it", "it is woken once",
                        "waiting for a kept command stops nothing")

            # Forgetting one message, then the person. The kept terminal of a finished Work still runs.
            event = owner.human("留一个终端")
            _, answer = owner.wire(model)
            _, _, _, answer = launch(answer, {"tty": True}, "run-left", "launch-left")
            reply(answer, "")
            owner.finished(event)
            owner.op("privacy", "erase", "command-source", owner.actor, json.dumps([first]))
            ctx.equal("a forgotten message leaves no run and no exit",
                      owner.rows("SELECT run,ended,exit_code FROM terminal_work_calls WHERE handle=?", handle), [(None, None, None)])
            before = physical()
            event = owner.human("再看那条命令", group=GROUP)
            _, answer = owner.wire(model)
            gone, answer = ask(answer, "read_command", {"id": "turn-run"}, "gone")
            ctx.equal("a forgotten command cannot be read", (gone.get("error"), physical()), ("run_not_found", before))
            reply(answer, "")
            owner.finished(event)
            sent = controls()
            owner.op("privacy", "forget", "command-owner", owner.actor)
            ctx.equal("a forgotten person's secrets leave the file, and no one else's",
                      json.loads(secrets.read_text()), {BOB: {"BOBS": {"value": OTHERS}}})
            ctx.equal("no run of a forgotten person is known any more",
                      owner.rows("SELECT count(*) FROM terminal_work_calls WHERE run IS NOT NULL OR ended IS NOT NULL"), [(0,)])
            time.sleep(2.5)
            ctx.equal("forgetting stops no process, as upstream", controls(), sent)

    with closing(sqlite3.connect(owner.svc.data / "core.sqlite")) as db:
        stored = "\n".join(db.iterdump())
    seen = "".join(p.read_text(encoding="utf-8") for p in peer.folder.iterdir() if p.is_file())
    ctx.check("no secret value is in the database or reaches the plugin",
              not any(value in text for value in (VALUE, OTHERS) for text in (stored, seen)))
    return {"policies": {k: p for k, (_, p) in POLICIES.items()}, "controls": controls(),
            "private_requests": [f["args"] for f in private]}
