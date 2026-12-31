"""One durable record for every command, followed to its end: a first answer with an error, a Host killed before the run
was bound, an exit whose acknowledgement was refused, a long output read by pages, a private command that times out, the
person's own computer that leaves and returns, and the commands an older store holds. Every Manager and computer is a
stand-in that records what reached it."""

import json
import os
import signal
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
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
    "over": ({"command": "x"}, "confirmed", "run-over"),
    "seen": ({"command": "x"}, "confirmed", "run-seen"),
    "failing": ({"command": "x"}, "failed", "run-failing"),
    "unbound": ({"command": "x"}, "failed", None),
    "late": ({"command": "x"}, "unknown", "run-late"),
    "dead": ({"command": "x"}, "failed", None),
}
# What was stored as the answers to them, by call.
TOLD = {
    "over": {"ok": True, "data": {"run_id": "run-over", "status": "succeeded", "pending": False, "exit_code": 0}},
    "seen": {"ok": True, "data": {"run_id": "run-seen", "status": "running", "pending": True}},
    "look": {"ok": True, "data": {"run_id": "run-seen", "status": "failed", "pending": False, "exit_code": 7}},
    "failing": {"ok": False, "error": "timeout",
                "data": {"run_id": "run-failing", "status": "failed", "pending": False, "exit_code": -9}},
    "unbound": {"ok": False, "error": "observation_failed", "data": {"run_id": "run-x", "status": "running", "pending": True}},
    "dead": {"ok": False, "error": "timeout",
             "data": {"run_id": "run-dead", "status": "failed", "pending": False, "exit_code": -9}},
}
# What came after its call was given up.
LATE = {
    "late": {"ok": True, "data": {"run_id": "run-late", "status": "succeeded", "pending": False, "exit_code": 4}},
}
# Commands of that store on a computer had no record: the turn, the arguments, the answer.
AWAY = {
    "far-over": ("turn", {"command": "x"}, {"status": "succeeded", "pending": False, "exit_code": 0}),
    "far-runs": ("turn", {"command": "x", "on_finish": "close"}, {"status": "running", "pending": True}),
    "far-loose": ("loose", {"command": "x"}, {"status": "running", "pending": True}),
    "far-early": ("early", {"command": "x"}, {"status": "running", "pending": True}),
    "far-read": ("turn", {"command": "x"}, {"status": "running", "pending": True}),
    "far-moved": ("turn", {"command": "x"}, {"status": "running", "pending": True}),
}
# Later looks at them: the run, the computer that answered, the answer.
LOOKS = {
    "look-read": ("far-read", "laptop", {"status": "failed", "pending": False, "exit_code": 5}),
    "look-moved": ("far-moved", "desktop", {"status": "failed", "pending": False, "exit_code": 6}),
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
            UPDATE executions SET work_id='work' WHERE id='turn';
            INSERT INTO work_runs VALUES('turn','work','start','start');
            INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
              VALUES(2,'scope','other','private','a','{ACTOR}','human','self',1,'{{}}','[]');
            INSERT INTO accepted_sources VALUES(2);
            INSERT INTO executions(id,source,original_actor,state) VALUES('loose',2,'{ACTOR}','held');
            INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
              VALUES(3,'scope','early','private','a','{ACTOR}','human','self',1,'{{}}','[]');
            INSERT INTO accepted_sources VALUES(3);
            INSERT INTO executions(id,source,original_actor,state) VALUES('early',3,'{ACTOR}','held');
            INSERT INTO root_budgets(root,max_requests,max_units) VALUES('early',2,400);
            INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,status,updated)
              VALUES('after','after','early','{ACTOR}','private','early','{{}}','cancelled',1);
            UPDATE executions SET work_id='after' WHERE id='early';
            INSERT INTO work_runs VALUES('early','after','accepted','accept');
            INSERT INTO device_origins VALUES('laptop','{ACTOR}');
            INSERT INTO personal_devices(id,token_hash,purpose,label,created) VALUES('laptop','hash','connector','laptop',1);
            COMMIT;""")
        for name, (args, state, run) in {**OLD, "read": ({"run_id": "run-tty"}, "confirmed", None),
                                          "look": ({"run_id": "run-seen"}, "confirmed", None)}.items():
            db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                       " VALUES('turn',?,'external','run_command','{}',?,'{}')", (name, state))
            db.execute("INSERT INTO host_calls(handle,plugin,revision,generation,execution,operation,method,args,state)"
                       " VALUES(?,'env','r1','g1','turn',?,'tool.call',?,?)", (name, name, json.dumps(args), state))
            if name in TOLD:
                db.execute("UPDATE host_calls SET result=? WHERE handle=?", (json.dumps(TOLD[name]), name))
            tool, launch = {"read": ("terminal_read", "tty"), "look": ("terminal_read", "seen")}.get(name, ("terminal_exec", None))
            db.execute("INSERT INTO terminal_work_calls(handle,work,plugin,deployment,tool,launch,run) VALUES(?,'work','env','d',?,?,?)",
                       (name, tool, launch, run))
        for name, (turn, args, data) in AWAY.items():
            db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                       " VALUES(?,?,'external','run_command','{}','confirmed','{}')", (turn, name))
            db.execute("INSERT INTO host_calls(handle,plugin,revision,generation,execution,operation,method,args,state,result)"
                       " VALUES(?,'env','r1','g1',?,?,'tool.call',?,'confirmed',?)",
                       (name, turn, name, json.dumps({**args, "device_id": "laptop"}),
                        json.dumps({"ok": True, "data": {"run_id": name, **data}})))
        for name, (run, device, data) in LOOKS.items():
            db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                       " VALUES('turn',?,'external','read_command','{}','confirmed','{}')", (name,))
            db.execute("INSERT INTO host_calls(handle,plugin,revision,generation,execution,operation,method,args,state,result)"
                       " VALUES(?,'env','r1','g1','turn',?,'tool.call',?,'confirmed',?)",
                       (name, name, json.dumps({"run_id": run, "device_id": device}),
                        json.dumps({"ok": True, "data": {"run_id": run, **data}})))
        for name, body in LATE.items():
            db.execute("INSERT INTO host_late_receipts VALUES(?,'confirmed',?)", (name, json.dumps(body)))
        db.commit()
        ctx.equal("the older store's commands have no foreign key violation",
                  db.execute("PRAGMA foreign_key_check").fetchall(), [])
    svc.command("migrate")
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
        kept = {r[0]: r[1:] for r in db.execute("SELECT handle,finish,stage,settled,run,launch FROM terminal_work_calls")}
        ends = {r[0]: r[1:] for r in db.execute("SELECT handle,ended,exit_code FROM terminal_work_calls WHERE ended IS NOT NULL")}
        places = dict(db.execute("SELECT handle,device FROM terminal_work_calls WHERE device IS NOT NULL"))
    ctx.equal("a command of an older store keeps what its own arguments say of its end", kept, {
        "tty": ("keep", "bound", 0, "run-tty", None), "tty-close": ("close", "bound", 0, "run-close", None),
        "pipe": ("wait", "bound", 0, "run-pipe", None), "pipe-keep": ("keep", "bound", 0, "run-keep", None),
        "lost": ("wait", "sent", 0, None, None), "refused": ("wait", "refused", 1, None, None),
        "read": (None, None, 0, None, "tty"),
        "over": ("wait", "ended", 0, "run-over", None), "seen": ("wait", "ended", 0, "run-seen", None),
        "failing": ("wait", "ended", 0, "run-failing", None), "unbound": ("wait", "sent", 0, None, None),
        "look": (None, None, 0, None, "seen"), "late": ("wait", "ended", 0, "run-late", None),
        "dead": ("wait", "ended", 0, "run-dead", None), "far-read": ("wait", "ended", 1, "far-read", None),
        "far-moved": ("wait", "bound", 0, "far-moved", None),
        "far-over": ("wait", "ended", 1, "far-over", None), "far-runs": ("close", "bound", 0, "far-runs", None)})
    ctx.equal("an older command's end is the one its stored answers tell", ends, {
        "over": ("succeeded", 0), "seen": ("failed", 7), "failing": ("failed", -9), "far-over": ("succeeded", 0),
        "late": ("succeeded", 4), "dead": ("failed", -9), "far-read": ("failed", 5)})
    ctx.equal("an older command on a computer has a record only where its Work is proven", places,
              dict.fromkeys(("far-over", "far-runs", "far-read", "far-moved"), "laptop"))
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

    def doubt(self, handle):
        return self.owner.rows("SELECT doubt FROM terminal_work_calls WHERE handle=?", handle)[0][0]

    def later(self, handle, seconds=601):
        """While the Host is stopped, that much time passes over a doubt."""
        with closing(sqlite3.connect(self.owner.svc.data / "core.sqlite")) as db:
            db.execute("UPDATE terminal_work_calls SET doubted=doubted-? WHERE handle=?", (seconds, handle))
            db.commit()

    def change(self, *steps):
        """While the Host is stopped, what no command of the operator does by itself."""
        with closing(sqlite3.connect(self.owner.svc.data / "core.sqlite")) as db:
            for sql, args in steps:
                db.execute(sql, args)
            db.commit()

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

        # Two finished Works that wait for their commands: one is forgotten without a forgotten message, as what a turn
        # was shown is, and for the other the next Host has no environment any more.
        (peer.folder / "ready.json").unlink()
        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            waiting = []
            for key in ("hidden", "stranded"):
                desk.open("等着的一条 " + key)
                handle, frame = send(key)
                bind(handle, "run-" + key)
                answer(frame, {"ok": True, "data": {"run_id": "run-" + key, "status": "running", "pending": True, "next_cursor": 0}})
                desk.told(key)
                desk.close()
                waiting.append(handle)
            hidden, stranded = waiting
            ctx.equal("both accepted finishes wait for their commands", [desk.work(h)[1] for h in waiting], ["active"] * 2)
        desk.change(
            ("UPDATE work_deferred_completions SET summary='words of the turn'", ()),
            ("INSERT INTO memory_read_redactions SELECT execution FROM host_calls WHERE handle=?", (hidden,)))
        ctx.equal("a forgotten command keeps no run, and the finish that waits for it no words",
                  (desk.record(hidden)[:4], owner.rows("SELECT d.work,d.summary FROM work_deferred_completions d ORDER BY d.rowid")),
                  (("unknown", None, None, None),
                   [(desk.work(hidden)[0], ""), (desk.work(stranded)[0], "words of the turn")]))
        with owner.svc.running(environment={**env, "YUKI_ENV_MANAGER_SOCKET": ""}):
            owner.until(lambda: [desk.work(h)[1] for h in waiting] == ["completed"] * 2 and desk.doubt(stranded) == "away")
            ctx.equal("a finish that nothing holds any more commits, without forgotten words",
                      [owner.rows("SELECT coalesce(summary,'') FROM work_nodes WHERE id=?", desk.work(h)[0]) for h in waiting],
                      [[("",)], [("words of the turn",)]])
            ctx.equal("without an environment its open command is not given up", desk.record(stranded)[:2], ("bound", "run-stranded"))
    return {"stages": owner.rows("SELECT stage,settled,count(*) FROM terminal_work_calls GROUP BY 1,2 ORDER BY 1,2"),
            "pages": pages, "manager": sorted({f["method"] for f in jobs.frames})}


def in_another_environment(ctx, manager):
    """A Manager that knows which store of runs it is: only the one a command went to can say what became of it."""
    owner = Owner(ctx, "command-managers", 63)
    peer = manager(owner, ctx.working / "managers-peer")
    secrets = owner.svc.data / "command.secrets.json"
    secrets.write_text(json.dumps({owner.actor: {NAME: {"value": VALUE}}}))
    secrets.chmod(0o600)

    def answer(frame, body):
        peer.seq += 1
        out = peer.folder / f"cmd-{peer.seq}.json"
        out.with_suffix(".tmp").write_text(json.dumps({"id": frame["id"], "reply": body}))
        out.with_suffix(".tmp").replace(out)

    with Recorder() as model, environment() as (address, jobs):
        jobs.become("first")
        env = {**os.environ, "YUKI_ENV_MANAGER_SOCKET": address}
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["terminal_exec", "terminal_read", "terminal_control"], grants=GRANTS))
        desk = Desk(ctx, owner, model)

        def send(key):
            reply(desk.answer, calls=[call(key, "run_command", {"command": "bounded fixture"})])
            frame = peer.take()
            return frame["params"]["handle"], frame

        def looked(handle):
            return [f for f in jobs.sent("get_code_run_by_request") if f["args"]["request_id"] == handle]

        def private(key):
            before = len(jobs.sent("terminal_exec_private"))
            reply(desk.answer, calls=[call(key, "run_command", {"command": "true", "secrets": [NAME]})])
            owner.until(lambda: len(jobs.sent("terminal_exec_private")) > before)
            return jobs.sent("terminal_exec_private")[-1]["request_id"]

        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())

            # Refusals whose code no list knows: the word that nothing was admitted closes the record.
            desk.open("两条没有被接下的命令")
            jobs.refusal = {"error": "a_code_of_tomorrow", "retryable": False, "admitted": False}
            refused = private("refused")
            shown = desk.told("refused")
            jobs.refusal = None
            turned, frame = send("turned")
            answer(frame, {"ok": False, "error": "another_code", "data": {"admitted": False}})
            again = desk.told("turned")
            ctx.equal("a command that was not admitted is closed with its own answer",
                      [desk.record(h) for h in (refused, turned)], [("refused", None, None, None, 1)] * 2)
            ctx.equal("the model reads why, and no bookkeeping",
                      [(s["ok"], s["error"], "admitted" in s) for s in (shown, again)],
                      [(False, "a_code_of_tomorrow", False), (False, "another_code", False)])
            desk.close()
            owner.until(lambda: desk.work(turned)[1] == "completed")
            ctx.equal("nobody looks for a command that was not admitted", looked(refused) + looked(turned), [])

            # An exit that one Manager keeps is not acknowledged to another.
            desk.open("环境换了一个")
            read, frame = send("read")
            ctx.equal("the record names the Manager before the command leaves",
                      owner.rows("SELECT manager FROM terminal_work_calls WHERE handle=?", read), [("first",)])
            ctx.equal("a command says which Manager it is meant for, whoever carries it",
                      (frame["params"]["arguments"].get("manager"),
                       [f.get("manager") for f in jobs.sent("terminal_exec_private")]), ("first", ["first"]))
            jobs.end(read, "run-read")
            first = jobs.become("second")
            answer(frame, {"ok": True, "data": {"run_id": "run-read", "status": "succeeded", "pending": False,
                                                "exit_code": 0, "output": "", "next_cursor": 0}})
            desk.told("read")
            time.sleep(4.5)
            ctx.equal("another Manager's word settles no exit",
                      (desk.record(read), jobs.sent("ack_code_completion")), (("ended", "run-read", "succeeded", 0, 0), []))
            jobs.become(*first)
            owner.until(lambda: desk.record(read)[4] == 1 and not jobs.outbox)

            # A command whose answer was lost, while another Manager answers.
            moved, frame = send("moved")
            jobs.start(moved, "run-moved")
            first = jobs.become("second")
            answer(frame, {})
            desk.told("moved")
            desk.close()
            owner.until(lambda: len(looked(moved)) > 3)
            ctx.equal("a Manager that never had a command does not lose it",
                      (desk.record(moved), desk.work(moved)[1]), (("sent", None, None, None, 0), "active"))
            jobs.become(*first)
            owner.until(lambda: desk.record(moved)[0] == "bound")
            jobs.end(moved, "run-moved")
            owner.until(lambda: desk.work(moved)[1] == "completed" and desk.record(moved)[4] == 1)
            ctx.equal("its own Manager still tells its run and its exit", desk.record(moved),
                      ("ended", "run-moved", "succeeded", 0, 1))

            # The Host itself still hands a private command over when the plugin goes away.
            desk.open("交接途中插件断了")
            jobs.held = threading.Event()
            try:
                carried = private("carried")
                gone = json.loads((peer.folder / "ready.json").read_bytes())["pid"]
                os.kill(gone, signal.SIGKILL)
                owner.until(lambda: owner.rows("SELECT state FROM host_calls WHERE handle=?", carried) == [("unknown",)])
                # The Host waits seven seconds for this answer; its loop would have looked twice by now.
                time.sleep(4.5)
                ctx.equal("a command that is still being handed over is not looked for",
                          (desk.record(carried), looked(carried)), (("sent", None, None, None, 0), []))
            finally:
                jobs.held.set()
            owner.until(lambda: desk.record(carried)[0] == "ended")
            ctx.equal("its late answer still ends its record", desk.record(carried)[:4],
                      ("ended", "private-" + carried, "succeeded", 0))
            ctx.equal("an answer that came after its call was given up leaves the Work a notice",
                      owner.rows("SELECT count(*) FROM work_mail WHERE source_key=?", "completion:" + carried), [(1,)])
            desk.told("carried")
            desk.close()
            ctx.equal("it was handed over once",
                      [f["request_id"] for f in jobs.sent("terminal_exec_private")].count(carried), 1)
            ctx.check("the Manager is asked for its name once, not before every command", len(jobs.sent("manager_identity")) <= 1)

        # The store a command went to never comes back.
        (peer.folder / "ready.json").unlink()
        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            desk.open("旧环境不再回来")
            orphan, frame = send("orphan")
            jobs.become("second")
            answer(frame, {})
            desk.told("orphan")
            desk.close()
            owner.until(lambda: desk.doubt(orphan) == "untold")
            ctx.equal("a replaced store is waited for at first", (desk.record(orphan)[0], desk.work(orphan)[1]), ("sent", "active"))
        desk.later(orphan)
        with owner.svc.running(environment=env):
            owner.until(lambda: desk.record(orphan)[0] == "unknown")
            ctx.equal("after a bounded time its command is unknown and holds its Work no longer; a late word still counts",
                      (desk.record(orphan), desk.work(orphan)[1]), (("unknown", None, None, None, 0), "completed"))

        # A Manager without a name cannot say that a command never was.
        jobs.become(None)
        (peer.folder / "ready.json").unlink()
        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            desk.open("环境没有名字")
            nameless, frame = send("nameless")
            answer(frame, {})
            desk.told("nameless")
            desk.close()
            owner.until(lambda: len(looked(nameless)) > 3)
            ctx.equal("a Manager without a name ends no command by not knowing it",
                      ("manager" in frame["params"]["arguments"], desk.record(nameless), desk.doubt(nameless), desk.work(nameless)[1]),
                      (False, ("sent", None, None, None, 0), "untold", "active"))
            jobs.end(nameless, "run-nameless")
            owner.until(lambda: desk.work(nameless)[1] == "completed")
            ctx.equal("its late report still counts", desk.record(nameless)[:4], ("ended", "run-nameless", "succeeded", 0))

            desk.open("交给了别的环境")
            replaced, frame = send("replaced")
            answer(frame, {"ok": False, "error": "environment_replaced", "data": {"admitted": False, "manager": "second"}})
            shown = desk.told("replaced")
            desk.close()
            ctx.equal("a command another Manager did not take is refused for certain, and the model reads no bookkeeping",
                      (desk.record(replaced), shown["error"], {"admitted", "manager"} & set(shown), looked(replaced)),
                      (("refused", None, None, None, 1), "environment_replaced", set(), []))
    return owner.rows("SELECT stage,settled,manager FROM terminal_work_calls ORDER BY rowid")


def http(owner, path, token=None, body=None):
    headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request("http://" + owner.svc.address + path, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=8) as response:
        value = json.load(response)
    return value.get("data", value)


def pair_app(owner):
    """The token of the person's own app."""
    code = owner.op("personal", "issue", owner.actor, str(uuid.uuid4()), "chat")["code"]
    return http(owner, "/client/v1/pair", body={"code": code, "device_label": "tea phone"})["token"]


class Shell(Computer):
    """A Connector whose commands go on until they are told to stop; `runs` outlives its connection."""

    def __init__(self, address, paired, runs, *, mute=False, unsure=False):
        threading.Thread.__init__(self, daemon=True)
        host, port = address.rsplit(":", 1)
        self.wire, self.runs, self.turn = Daemon((host, int(port)), paired["token"]), runs, threading.Lock()
        self.commands, self.acks, self.failure = [], [], None
        # Whether a start gives no answer, and whether it goes away over a look or over a stop instead of answering.
        self.slow, self.mute, self.unsure = False, mute, unsure
        # How many new stops fail. Its journal answers a repeated request with the first receipt, a failure too.
        self.failing, self.receipts = 0, {}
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
                    result = self.answer(frame)
                    if result is not None:
                        self.send({"type": "response", "id": frame["id"], "result": result})
        except (OSError, ValueError, KeyError) as error:
            self.failure = repr(error)
        finally:
            self.wire.close()

    def leave(self):
        self.wire.socket.shutdown(socket.SHUT_RDWR)
        self.join(timeout=5)

    def hang_up(self):
        time.sleep(0.5)
        self.wire.socket.shutdown(socket.SHUT_RDWR)

    def answer(self, frame):
        run = frame["run_id"]
        match frame["resource"], frame["action"]:
            case "terminal", "exec" if self.slow:
                self.runs[run] = {"run_id": run, "status": "unknown", "pending": True,
                                  "reason": "original_dispatch_not_confirmed"}
                return None
            case "terminal", "exec":
                self.runs[run] = {"run_id": run, "request_id": frame["id"], "admitted": True, "status": "running", "pending": True}
                return self.runs[run]
            case "terminal", "get" if self.mute:
                return self.hang_up()
            case "terminal", "get":
                return self.runs.get(frame["arguments"]["operation_id"], {"status": "not_found"})
            case "terminal", "read" if self.runs[run].get("reason") == "original_dispatch_not_confirmed":
                # No process yet: a read alone cannot tell it from one whose owner is gone.
                return {**self.runs[run], "reason": "process_owner_lost", "output": "", "next_cursor": 0}
            case "terminal", "read":
                return {**self.runs[run], "output": "", "next_cursor": 0}
            case "terminal", "close" | "cancel" if self.unsure:
                return self.hang_up()
            case "terminal", "close" | "cancel" if frame["id"] in self.receipts:
                return self.receipts[frame["id"]]
            case "terminal", "close" | "cancel" if self.failing:
                self.failing -= 1
                self.receipts[frame["id"]] = {"status": "unknown", "reason": "native_result_not_confirmed", "error_type": "OSError"}
                return self.receipts[frame["id"]]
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
            ctx.equal("each record says that the Host carries its command there",
                      owner.rows("SELECT DISTINCT way FROM terminal_work_calls WHERE device IS NOT NULL"), [("host",)])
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


def on_changing_computer(ctx, manager, pair):
    """The Connector's own words for a slow start and a lost observation (EXT-014 holds them against the package),
    a stop with an unknown outcome, and an exit it never reports."""
    owner = Owner(ctx, "computer-phases", 63)
    peer = manager(owner, ctx.working / "computer-phases-peer")
    with Recorder() as model:
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["terminal_exec", "terminal_read", "terminal_control"], grants=GRANTS))
        desk, runs = Desk(ctx, owner, model), {}
        with owner.svc.running():
            started = time.monotonic()
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            paired = pair(owner, owner.actor)
            app = pair_app(owner)

            def connect(**how):
                before = owner.rows("SELECT connection FROM agent_links")
                computer = Shell(owner.svc.address, paired, runs, **how)
                computer.start()
                owner.until(lambda: owner.rows("SELECT connection FROM agent_links") not in ([], before))
                return computer

            def launch(key, finish):
                return desk.ask(key, "run_command", {"command": "serve", "device": paired["device_id"], "on_finish": finish})["id"]

            computer = connect()
            desk.open("电脑上启动得很慢")
            computer.slow = True
            reply(desk.answer, calls=[call("slow", "run_command", {"command": "serve", "device": paired["device_id"]})])
            owner.until(lambda: computer.did("exec"))
            slow = computer.did("exec")[0][1]
            computer.leave()
            desk.told("slow")
            desk.close()
            computer = connect(mute=True)
            computer.join(timeout=10)
            time.sleep(2.5)
            ctx.equal("a look that got no answer says nothing of the command, only that the computer is away",
                      (desk.doubt(slow), computer.did("get")), ("away", [("get", slow)]))
            computer = connect()
            owner.until(lambda: len(computer.did("get")) > 3)
            ctx.equal("a command that is only starting on the computer is not lost",
                      (desk.record(slow), desk.work(slow)[1]), (("sent", None, None, None, 0), "active"))
            ctx.equal("nor asked for in a way that would call it lost", computer.did("read"), [])
            del runs[slow]["reason"]
            runs[slow].update(status="running", admitted=True)
            owner.until(lambda: desk.record(slow)[0] == "bound")
            listed = http(owner, "/agents/v1/terminals", app)["items"]
            ctx.equal("a run whose first answer never came is in its owner's list",
                      [(r["run_id"], r["device_id"], r["status"], r["pending"]) for r in listed],
                      [(slow, paired["device_id"], "running", True)])
            runs[slow].update(status="unknown", reason="terminal_observation_lost")
            computer.leave()
            computer = connect()
            owner.until(lambda: desk.record(slow)[0] == "unknown")
            ctx.equal("a command whose observation broke off is unknown, and holds its Work no longer",
                      (desk.record(slow)[1:], desk.work(slow)[1]), ((slow, None, None, 1), "completed"))

            desk.open("电脑上两条，一条要关")
            quiet, stubborn = launch("quiet", "wait"), launch("stubborn", "close")
            desk.close()
            desk.open("电脑上再来一条，用完就关")
            last = launch("last", "close")
            links, computer.unsure = [computer], True
            desk.close()
            computer.join(timeout=10)
            links.append(connect(unsure=True))
            links[1].join(timeout=10)
            computer = connect()
            links.append(computer)

            def stops(run):
                return [c["id"] for link in links for c in link.commands
                        if c["action"] in ("close", "cancel") and c["run_id"] == run]
            owner.until(lambda: desk.record(last)[0] == "ended")
            asked = stops(last)
            ctx.equal("a stop that was not accepted is asked again as the same request", asked, ["worker-close:" + last] * 3)

            # Its report never comes, and the connection stays.
            runs[quiet].update(status="succeeded", pending=False, exit_code=3)
            ctx.equal("nothing told the Host of the exit yet", desk.record(quiet)[0], "bound")
            deadline = time.monotonic() + 75
            while desk.record(quiet)[0] != "ended" and time.monotonic() < deadline:
                time.sleep(0.5)
            ctx.equal("an exit without a report is found while the computer stays connected",
                      (desk.record(quiet), computer.failure), (("ended", quiet, "succeeded", 3, 1), None))
            owner.until(lambda: desk.record(stubborn)[0] == "ended")
            ctx.equal("each command went to the computer once", sorted(r for link in links for a, r in link.did("exec")),
                      sorted((quiet, stubborn, last)))

            desk.open("第一次没关掉")
            stuck = launch("stuck", "close")
            computer.failing = 1
            desk.close()
            owner.until(lambda: desk.record(stuck)[0] == "ended")
            ctx.equal("a stop whose failure the computer keeps is ordered anew, under the number of the record",
                      (stops(stuck), owner.rows("SELECT stops FROM terminal_work_calls WHERE handle=?", stuck)),
                      (["worker-close:" + stuck, "worker-close:" + stuck + ":1"], [(1,)]))

            desk.open("失联以后又有了结果")
            vanished = launch("vanished", "wait")
            runs[vanished].update(status="unknown", reason="process_owner_lost")
            computer.leave()
            computer = connect()

            def notices():
                return owner.rows("SELECT source_key,body IS NOT NULL FROM work_mail WHERE work=? ORDER BY id", desk.work(vanished)[0])
            owner.until(lambda: desk.record(vanished)[0] == "unknown")
            ctx.equal("a lost command leaves its Work a notice with a number of its own", notices(), [(f"lost:{vanished}:1", 1)])
            del runs[vanished]["reason"]
            computer.completed(vanished)
            owner.until(lambda: desk.record(vanished)[0] == "ended")
            ctx.equal("its end after all withdraws the unread notice of its loss", notices(),
                      [(f"lost:{vanished}:1", 0), (f"completion:{vanished}", 1)])
            desk.ask("look-vanished", "read_command", {"id": vanished})
            desk.close()

            desk.open("启动到一半就没有下文")
            far, idle = launch("far", "wait"), launch("idle", "keep")
            computer.slow = True
            reply(desk.answer, calls=[call("cut", "run_command", {"command": "serve", "device": paired["device_id"]})])
            cut = owner.until(lambda: [r for _, r in computer.did("exec") if r not in (quiet, stubborn, last, stuck, far, idle)])[0]
            computer.leave()
            desk.told("cut")
            desk.close()
            runs[far].update(status="unknown", reason="native_result_not_confirmed")
            computer = connect()
            owner.until(lambda: computer.did("get").count(("get", far)) > 3)
            ctx.equal("a look that failed at the computer does not end the command, however often",
                      (desk.record(far)[0], desk.doubt(far)), ("bound", "untold"))
            runs[far].update(status="running")
            del runs[far]["reason"]
            owner.until(lambda: desk.doubt(cut) == "untold" and desk.doubt(far) is None)
            computer.leave()
            owner.until(lambda: desk.doubt(far) == "away")
            ctx.equal("a computer that left takes no doubt back and gives nothing up",
                      (desk.doubt(cut), desk.record(cut)[0], desk.record(far)[0], desk.work(far)[1]),
                      ("untold", "sent", "bound", "active"))
            took = round(time.monotonic() - started, 1)
        desk.later(cut)
        for run in (far, idle):
            desk.later(run, 8 * 24 * 3600)
        with owner.svc.running():
            owner.until(lambda: desk.record(far)[0] == "unknown")
            ctx.equal("a computer that stays away for a week holds no Work by its command, and the shorter wait needs its word",
                      (desk.record(far), desk.record(cut)[0]), (("unknown", far, None, None, 0), "sent"))
            computer = Shell(owner.svc.address, paired, runs)
            computer.start()
            owner.until(lambda: desk.record(cut)[0] == "unknown")
            ctx.equal("a start nobody can confirm is unknown after a bounded time, neither done nor refused",
                      (desk.record(cut), desk.work(cut)[1]), (("unknown", None, None, None, 0), "completed"))
            ctx.equal("a kept command that nobody waits for is not given up", desk.record(idle)[0], "bound")
            desk.open("后来加入任务的一条")
            joined = desk.event
            desk.close()
            computer.leave()

        # A message that joined a Work after its command was sent is forgotten: the command is not known any more.
        desk.change(("INSERT INTO work_sources VALUES(?,?)", (desk.work(vanished)[0], joined)))
        with owner.svc.running():
            def known():
                return vanished in [r["run_id"] for r in http(owner, "/agents/v1/terminals", app)["items"]]
            before = known()
            owner.op("privacy", "erase", "joined-source", owner.actor, json.dumps([joined]))
            try:
                http(owner, "/agents/v1/terminals/" + vanished, app)
                single = "shown"
            except urllib.error.HTTPError as refused:
                single = refused.code
            ctx.equal("a command whose Work lost a source is in no list and cannot be read", (before, known(), single), (True, False, 404))
    return {"seconds": took, "listed": listed}


def exercise(ctx, manager, pair):
    """`manager` makes the installed plugin's peer, `pair` pairs a Connector device for a person."""
    return {"upgrade": upgrade(ctx), "environment": in_environment(ctx, manager), "computer": on_computer(ctx, manager, pair),
            "managers": in_another_environment(ctx, manager), "phases": on_changing_computer(ctx, manager, pair)}
