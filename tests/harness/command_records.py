"""One durable record for every command, followed to its end: a first answer with an error, a Host killed before the run
was bound, an exit whose acknowledgement was refused, a long output read by pages, a private command that times out, the
person's own computer that leaves and returns, and the commands an older store holds. Every Manager and computer is a
stand-in that records what reached it."""

import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.harness.device_link import Computer
from tests.harness.service import Service, previous_schema
from tests.harness.turn_commands import NAME, VALUE, environment
from tests.peers.chat.recorder import Recorder
from tests.peers.personal.wire4 import Daemon

GRANTS = '["tool.call","terminal.work","forget.owner"]'
DEVICE = "tests/integration/test_device_finish_policy_e2e.py::"
REVIEW = "tests/unit/test_local_device_supervision_review.py::"
ACTOR = "00000000-0000-4000-8000-000000000088"
# Commands of a store at schema 124: their arguments, the state of their call, their run.
OLD = {
    "tty": ({"command": "x", "tty": True}, "confirmed", "run-tty"),
    "tty-close": ({"command": "x", "tty": True, "on_finish": "close"}, "confirmed", "run-close"),
    "pipe": ({"command": "x"}, "confirmed", "run-pipe"),
    "pipe-keep": ({"command": "x", "on_finish": "keep"}, "confirmed", "run-keep"),
    "lost": ({"command": "x", "tty": False}, "unknown", None),
    "refused": ({"command": "x"}, "failed", None),
}


def upgrade(ctx):
    """Commands of an older store keep what they were told to do at the end."""
    svc = Service(ctx, ctx.working / "old-commands")
    previous_schema(ctx, svc.data, 124)
    store = svc.data / "core.sqlite"
    with closing(sqlite3.connect(store)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(f"""BEGIN;
            INSERT INTO persons(id) VALUES('{ACTOR}');
            INSERT INTO accounts VALUES('a','qq','old','1'),('b','qq','old','2');
            INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed)
              VALUES('human','a','{ACTOR}','person','active',1),('self','b',NULL,'self','active',1);
            INSERT INTO entries(id,scope,actor_stage,bot_stage) VALUES('private','private','human','self');
            INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
              VALUES(1,'scope','key','private','a','{ACTOR}','human','self',1,'{{}}','[]');
            INSERT INTO accepted_sources VALUES(1);
            INSERT INTO host_installations(plugin,namespace,revision,grants,tools,enabled) VALUES('env','env','r1','[]','[]',0);
            INSERT INTO executions(id,source,original_actor,state) VALUES('turn',1,'{ACTOR}','held');
            INSERT INTO root_budgets(root,max_requests,max_units) VALUES('turn',2,400);
            INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,status,updated)
              VALUES('work','work','turn','{ACTOR}','private','turn','{{}}','active',1);
            COMMIT;""")
        for name, (args, state, run) in {**OLD, "read": ({"run_id": "run-tty"}, "confirmed", None)}.items():
            db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                       " VALUES('turn',?,'external','run_command','{}',?,'{}')", (name, state))
            db.execute("INSERT INTO host_calls(handle,plugin,revision,generation,execution,operation,method,args,state)"
                       " VALUES(?,'env','r1','g1','turn',?,'tool.call',?,?)", (name, name, json.dumps(args), state))
            tool, launch = ("terminal_read", "tty") if name == "read" else ("terminal_exec", None)
            db.execute("INSERT INTO terminal_work_calls(handle,work,plugin,deployment,tool,launch,run) VALUES(?,'work','env','d',?,?,?)",
                       (name, tool, launch, run))
        db.commit()
        ctx.equal("the older store's commands have no foreign key violation",
                  db.execute("PRAGMA foreign_key_check").fetchall(), [])
    svc.command("migrate")
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
        kept = {r[0]: r[1:] for r in db.execute("SELECT handle,finish,stage,settled,run,launch FROM terminal_work_calls")}
    ctx.equal("a command of an older store keeps what its own arguments say of its end", kept, {
        "tty": ("keep", "bound", 0, "run-tty", None), "tty-close": ("close", "bound", 0, "run-close", None),
        "pipe": ("wait", "bound", 0, "run-pipe", None), "pipe-keep": ("keep", "bound", 0, "run-keep", None),
        "lost": ("wait", "sent", 0, None, None), "refused": ("wait", "refused", 1, None, None),
        "read": (None, None, 0, None, "tty")})
    return kept


class Desk:
    """What the tests of both places share: the model's turns and the records."""

    def __init__(self, ctx, owner, model):
        self.ctx, self.owner, self.model, self.answer, self.event = ctx, owner, model, None, None

    def open(self, text):
        self.event = self.owner.human(text)
        _, self.answer = self.owner.wire(self.model)

    def close(self):
        reply(self.answer, "")
        self.owner.finished(self.event)

    def told(self, key):
        """What the model reads back from this call."""
        wire, self.answer = self.owner.wire(self.model, timeout=30)
        return next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == key)

    def ask(self, key, name, args):
        reply(self.answer, calls=[call(key, name, args)])
        return self.told(key)

    def record(self, handle):
        return self.owner.rows("SELECT stage,run,ended,exit_code,settled FROM terminal_work_calls WHERE handle=?", handle)[0]

    def work(self, handle):
        return self.owner.rows("SELECT w.id,w.status FROM terminal_work_calls t JOIN work_nodes w ON w.id=t.work"
                               " WHERE t.handle=?", handle)[0]


def in_environment(ctx, manager):
    owner = Owner(ctx, "command-records", 63)
    peer = manager(owner, ctx.working / "records-peer")
    secrets = owner.svc.data / "command.secrets.json"
    secrets.write_text(json.dumps({owner.actor: {NAME: {"value": VALUE}}}))
    secrets.chmod(0o600)

    def answer(frame, body):
        """The plugin's own answer, an error included."""
        peer.seq += 1
        out = peer.folder / f"cmd-{peer.seq}.json"
        out.with_suffix(".tmp").write_text(json.dumps({"id": frame["id"], "reply": body}))
        out.with_suffix(".tmp").replace(out)

    def frames(handle):
        sent = (peer.folder / "frames.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["params"]["handle"] for line in sent].count(handle)

    with Recorder() as model, environment() as (address, jobs):
        env = {**os.environ, "YUKI_ENV_MANAGER_SOCKET": address, "COMPUTER_SCREENSHOT_MAX_DIMENSION": "800",
               "COMPUTER_SCREENSHOT_MAX_PIXELS": "500000"}
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["terminal_exec", "terminal_read", "terminal_control", "browser_action"], grants=GRANTS))
        desk = Desk(ctx, owner, model)

        def send(key, args=None):
            """A command that reached the plugin, not answered yet."""
            reply(desk.answer, calls=[call(key, "run_command", {"command": "bounded fixture", **(args or {})})])
            frame = peer.take()
            return frame["params"]["handle"], frame

        def bind(handle, run):
            jobs.start(handle, run)
            peer.rpc("terminal.scope", {"handle": handle})
            peer.rpc("terminal.bind", {"handle": handle, "request_id": handle, "run_id": run})

        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())

            # An answer the Host cannot read, of a command the Manager never took.
            desk.open("一条下落不明的命令")
            nowhere, frame = send("nowhere")
            answer(frame, {})
            desk.told("nowhere")
            desk.close()
            owner.until(lambda: desk.record(nowhere)[0] == "unknown")
            ctx.equal("a command nobody knows ends as unknown and holds its Work no longer",
                      (desk.record(nowhere), desk.work(nowhere)[1]), (("unknown", None, None, None, 1), "completed"))

            # Two first answers with an error: one names its run, the other does not.
            desk.open("两条先报错的命令")
            named, frame = send("named")
            bind(named, "run-named")
            answer(frame, {"ok": False, "error": "observation_failed",
                           "data": {"run_id": "run-named", "status": "running", "pending": True}})
            shown = desk.told("named")
            ctx.equal("an error about a run that goes on names the run and does not say that nothing ran",
                      (shown["ok"], shown["error"], shown["id"], shown["status"], shown["message"]),
                      (False, "observation_failed", "run-named", "running", "执行没有完成"))
            silent, frame = send("silent")
            jobs.start(silent, "run-silent")
            answer(frame, {"ok": False, "error": "observation_failed"})
            desk.told("silent")
            desk.close()
            owner.until(lambda: desk.record(silent)[0] == "bound")
            ctx.equal("a run is found by its original request whatever the first answer said",
                      (desk.record(named)[:2], desk.record(silent)[:2]), (("bound", "run-named"), ("bound", "run-silent")))
            jobs.end(named, "run-named")
            owner.until(lambda: desk.record(named)[0] == "ended")
            ctx.equal("its Work waits for the run behind an error", desk.work(silent)[1], "active")
            jobs.end(silent, "run-silent", "failed", 7)
            owner.until(lambda: desk.work(silent)[1] == "completed" and not jobs.outbox)
            ctx.equal("each exit is the run's own", [desk.record(h)[2:4] for h in (named, silent)],
                      [("succeeded", 0), ("failed", 7)])

            # A long output of a command its time limit stopped.
            desk.open("读一条超时命令的输出")
            paged, frame = send("paged", {"timeout_seconds": 1})
            bind(paged, "run-paged")
            answer(frame, {"ok": True, "data": {"run_id": "run-paged", "status": "running", "pending": True, "next_cursor": 0}})
            desk.told("paged")
            jobs.end(paged, "run-paged", "failed", -9, error="timeout")
            owner.until(lambda: desk.record(paged)[0] == "ended")
            pages, cursor = [], "0"
            for key, output, after in (("page-1", "first ", 6), ("page-2", "second", 12)):
                reply(desk.answer, calls=[call(key, "read_command", {"id": "run-paged", "cursor": cursor})])
                frame = peer.take()
                asked = int(frame["params"]["arguments"]["cursor"])
                answer(frame, {"ok": False, "error": "timeout", "data": {
                    "run_id": "run-paged", "status": "failed", "pending": False, "exit_code": -9, "output": output,
                    "next_cursor": after}})
                shown = desk.told(key)
                cursor = shown["next_cursor"]
                pages.append((asked, shown["output"], cursor, shown["status"], shown["exit_code"], shown["error"], shown["message"]))
            why = ("failed", -9, "timeout", "命令已经结束：超过 timeout_seconds 设的时限，被停止")
            ctx.equal("a timed-out command is read page by page and keeps its reason",
                      pages, [(0, "first ", "6", *why), (6, "second", "12", *why)])

            # A command with a person's secret that its time limit stopped.
            jobs.private = {"status": "failed", "error": "timeout", "exit_code": -15}
            shown = desk.ask("private", "run_command", {"command": "sleep 9", "secrets": [NAME], "timeout_seconds": 1})
            private = jobs.sent("terminal_exec_private")[0]["request_id"]
            ctx.equal("a private command that timed out keeps its run, its exit and its masked output",
                      {k: shown.get(k) for k in ("ok", "error", "id", "status", "exit_code", "output", "message")},
                      {"ok": False, "error": "timeout", "id": "private-" + private, "status": "failed", "exit_code": -15,
                       "output": "token [REDACTED]\n", "message": why[3]})
            ctx.equal("its record has the same exit", desk.record(private)[:4], ("ended", "private-" + private, "failed", -15))

            reply(desk.answer, calls=[call("page-shot", "browser", {"action": "screenshot"})])
            frame = peer.take()
            limits = frame["params"]["arguments"]
            ctx.equal("a browser picture has the deployment's own limits", (limits["max_dimension"], limits["max_pixels"]),
                      (800, 500000))
            answer(frame, {"ok": True, "data": {"tabs": []}})
            desk.told("page-shot")
            desk.close()
            owner.until(lambda: not owner.rows("SELECT 1 FROM terminal_work_calls WHERE stage IS NOT NULL AND settled=0"))

        # The Host dies after the command left and before its run was bound.
        server = subprocess.Popen([*owner.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True, env=env)
        try:
            ctx.equal("the Host that will die is ready", json.loads(server.stdout.readline())["status"], "ready")
            desk.open("跑到一半断电")
            killed, _ = send("killed")
            jobs.start(killed, "run-killed")
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()
        ctx.equal("the record was written before the command left", desk.record(killed), ("sent", None, None, None, 0))
        with owner.svc.running(environment=env):
            desk.told("killed")
            desk.close()
            owner.until(lambda: desk.record(killed)[0] == "bound")
            ctx.equal("after a crash the original run is found and its Work waits for it",
                      (desk.record(killed)[1], desk.work(killed)[1]), ("run-killed", "active"))
            # The Manager keeps the last exit: its acknowledgement fails until the Host stops.
            jobs.forgets = False
            jobs.end(killed, "run-killed")
            owner.until(lambda: desk.work(killed)[1] == "completed")
            ctx.equal("an exit is not settled before it is acknowledged", desk.record(killed),
                      ("ended", "run-killed", "succeeded", 0, 0))
        ctx.equal("the last exit is still in the outbox", len(jobs.outbox), 1)
        jobs.forgets = True
        with owner.svc.running(environment=env):
            owner.until(lambda: not jobs.outbox and desk.record(killed)[4] == 1)
            ctx.equal("the last exit is acknowledged after a restart, though no command runs any more",
                      (desk.record(killed), model.wires.empty()), (("ended", "run-killed", "succeeded", 0, 1), True))
        ctx.equal("no command was sent twice", [frames(h) for h in (nowhere, named, silent, paged, killed)], [1] * 5)
    return {"stages": owner.rows("SELECT stage,settled,count(*) FROM terminal_work_calls GROUP BY 1,2 ORDER BY 1,2"),
            "pages": pages, "manager": sorted({f["method"] for f in jobs.frames})}


class Shell(Computer):
    """A Connector whose commands go on until they are told to stop; `runs` outlives its connection."""

    def __init__(self, address, paired, runs):
        threading.Thread.__init__(self, daemon=True)
        host, port = address.rsplit(":", 1)
        self.wire, self.runs, self.turn = Daemon((host, int(port)), paired["token"]), runs, threading.Lock()
        self.commands, self.acks, self.failure = [], [], None
        self.send({"type": "hello", "protocol_version": 5, "device_id": paired["device_id"], "instances": [],
                   "device_capabilities": {}})

    def send(self, frame):
        with self.turn:
            self.wire.send(frame)

    def run(self):
        try:
            while (frame := self.wire.receive()) is not None:
                if frame["type"] == "ack":
                    self.acks.append(frame["event_id"])
                elif frame["type"] == "command":
                    self.commands.append(frame)
                    self.send({"type": "response", "id": frame["id"], "result": self.answer(frame)})
        except (OSError, ValueError, KeyError) as error:
            self.failure = repr(error)
        finally:
            self.wire.close()

    def leave(self):
        self.wire.socket.shutdown(socket.SHUT_RDWR)
        self.join(timeout=5)

    def answer(self, frame):
        run = frame["run_id"]
        match frame["resource"], frame["action"]:
            case "terminal", "exec":
                self.runs[run] = {"run_id": run, "request_id": frame["id"], "admitted": True, "status": "running", "pending": True}
                return self.runs[run]
            case "terminal", "get":
                return self.runs.get(frame["arguments"]["operation_id"], {"status": "not_found"})
            case "terminal", "read":
                return {**self.runs[run], "output": "", "next_cursor": 0}
            case "terminal", "close" | "cancel":
                self.runs[run].update(status="cancelled", pending=False, exit_code=-9)
                return self.runs[run]
        raise ValueError("unexpected command " + frame["resource"] + "." + frame["action"])

    def completed(self, run):
        self.runs[run].update(status="succeeded", pending=False, exit_code=0)
        result = {k: self.runs[run][k] for k in ("run_id", "status", "pending", "exit_code")}
        self.send({"type": "terminal_event", "event_id": "completed-" + run, "kind": "completed", "run_id": run,
                   "request_id": run, "result": result})

    def did(self, *actions):
        return [(c["action"], c["run_id"]) for c in self.commands if c["action"] in actions]


def on_computer(ctx, manager, pair):
    owner = Owner(ctx, "computer-records", 63)
    peer = manager(owner, ctx.working / "computer-records-peer")
    with Recorder() as model:
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["terminal_exec", "terminal_read", "terminal_control"], grants=GRANTS))
        desk, runs = Desk(ctx, owner, model), {}
        with owner.svc.running():
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            paired = pair(owner, owner.actor)

            def connect():
                computer = Shell(owner.svc.address, paired, runs)
                computer.start()
                return computer

            def launch(key, finish):
                shown = desk.ask(key, "run_command", {"command": "serve", "device": paired["device_id"], "on_finish": finish})
                ctx.equal("the command goes on at the computer: " + key, (shown.get("status"), shown.get("ok") is not False), ("running", True))
                return shown["id"]

            before = owner.rows("SELECT count(*) FROM agent_links")
            computer = connect()
            owner.until(lambda: owner.rows("SELECT count(*) FROM agent_links") != before)

            desk.open("电脑上跑三条")
            awaited, kept, later = launch("awaited", "wait"), launch("kept", "keep"), launch("later", "close")
            desk.close()
            desk.open("电脑上跑一条，用完就关")
            closing_run = launch("closing", "close")
            others = (awaited, kept, later)
            ctx.equal("the choice for the end stays with the Host",
                      [sorted(c["arguments"]) for c in computer.commands if c["action"] == "exec"], [["command"]] * 4)
            computer.leave()
            desk.close()
            time.sleep(2.5)
            ctx.equal("a computer that left leaves its commands open",
                      [desk.record(r)[0] for r in (*others, closing_run)], ["bound"] * 4)
            ctx.equal("a finished Work's command on it is not closed yet", computer.did("close", "cancel"), [])
            ctx.equal("only the Work that was told to wait goes on",
                      [desk.work(r)[1] for r in (awaited, closing_run)], ["active", "completed"])

            links = [computer, connect()]
            owner.until(lambda: desk.record(closing_run)[0] == "ended")
            ctx.equal("the close reaches the computer when it is back, and no other Work's command",
                      links[1].did("close", "cancel"), [("close", closing_run)])
            ctx.equal("the others still run", [desk.record(r)[0] for r in others], ["bound"] * 3)
            links[1].completed(awaited)
            owner.until(lambda: desk.work(awaited)[1] == "completed" and desk.record(later)[0] == "ended")
            ctx.check("the waiting Work finishes as accepted, without another request", model.wires.empty())

            desk.open("电脑上跑一条，等它")
            watched = launch("watched", "keep")
            waiting = desk.work(watched)[0]
            reply(desk.answer, calls=[call("wait", "wait", {"for": [{"run": watched}]})])
            owner.until(lambda: owner.rows("SELECT state FROM work_waits WHERE work=?", waiting) == [("armed",)])
            links[1].leave()
            links.append(connect())
            links[2].completed(watched)
            links[2].completed(watched)
            wire, desk.answer = owner.wire(model, timeout=30)
            ctx.check("an exit on the computer wakes the Work that waits for it",
                      f"run:{watched}:succeeded" in json.dumps(wire["messages"], ensure_ascii=False))
            reply(desk.answer, "")
            owner.until(lambda: desk.work(watched)[1] == "completed")
            time.sleep(2.5)
            ctx.equal("it is woken once, though the report came twice",
                      (owner.rows("SELECT kind,count(*) FROM work_mail WHERE work=? GROUP BY kind ORDER BY kind", waiting),
                       owner.rows("SELECT state FROM work_waits WHERE work=?", waiting), model.wires.empty()),
                      ([("sandbox_completion", 1), ("wait_signal", 1)], [("woke",)], True))
            ctx.equal("each report is acknowledged", [c.acks for c in links],
                      [[], ["completed-" + awaited], ["completed-" + watched] * 2])
            ctx.equal("each command on the computer has its own end", [desk.record(r) for r in (*others, closing_run, watched)],
                      [("ended", awaited, "succeeded", 0, 1), ("bound", kept, None, None, 0),
                       ("ended", later, "cancelled", -9, 1), ("ended", closing_run, "cancelled", -9, 1),
                       ("ended", watched, "succeeded", 0, 1)])
            ctx.equal("each command went to the computer once", [r for c in links for r in c.did("exec")],
                      [("exec", r) for r in (*others, closing_run, watched)])
            ctx.equal("each close went to the computer once", [r for c in links for r in c.did("close", "cancel")],
                      [("close", closing_run), ("close", later)])
            links[2].leave()
        ctx.equal("no command on the computer reaches the plugin", list(peer.folder.glob("call-*.json")), [])
        ctx.witness(DEVICE + "test_close_reaches_an_offline_computer_after_it_returns",
                    "a computer that left leaves its commands open", "a finished Work's command on it is not closed yet",
                    "the close reaches the computer when it is back, and no other Work's command", "the others still run")
        ctx.witness(REVIEW + "test_local_terminal_completion_reaches_original_owned_wait",
                    "an exit on the computer wakes the Work that waits for it", "it is woken once, though the report came twice",
                    "each command went to the computer once")
    return [c.did("exec", "get", "read", "close") for c in links]


def exercise(ctx, manager, pair):
    """`manager` makes the installed plugin's peer, `pair` pairs a Connector device for a person."""
    return {"upgrade": upgrade(ctx), "environment": in_environment(ctx, manager), "computer": on_computer(ctx, manager, pair)}
