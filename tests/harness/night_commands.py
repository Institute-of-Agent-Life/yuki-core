"""Steering the memory's own work from chat, on the real owner: `/ai admin memory …` typed by an administrator.

The auxiliary fixture peer is installed as the image installs its upkeep plugin, and this file takes that plugin's
part: it asks the Host for the next item, makes the one call the Host names and has the Host read the reply. The
model is a loopback recorder; nothing is paid.
"""
import json
import os
import queue
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager

from tests.harness.compact import Owner
from tests.harness.json_file import read_json
from tests.peers.chat.recorder import Recorder

GRANTS = ["maintenance.upkeep." + name for name in
          ("open", "candidates", "queue", "next", "settle", "finish", "rollback")] + [
          "llm.complete", "llm.result", "forget.owner"]
# Two memories of each subject say nearly the same; no word is shared between subjects.
PAIRS = (("tea", "drinks green tea mornings", "drinks green tea evenings"),
         ("boat", "repairs wooden sailboat lisbon", "repairs wooden sailboat porto"),
         ("maps", "collects railway maps vienna", "collects railway maps prague"))
# The two that are settled, restored and joined by hand before the plan is made.
APART = ("chess", "studies chess endgames breakfast", "studies chess endgames supper")
PREFIX = "/ai admin memory "


class Night:
    def __init__(self, ctx, sdk):
        self.ctx, self.sent = ctx, 0
        self.o = Owner(ctx, "night-commands", 67)
        self.folder = ctx.working / "night-peer"
        self.folder.mkdir()
        declared = ctx.working / "night-plugins.toml"
        declared.write_text("\n".join([
            "[[plugins]]", 'id="memory-upkeep"', 'namespace="official.memory-upkeep"',
            "program=" + json.dumps(sys.executable),
            "args=" + json.dumps([str(ctx.root / "tests/peers/aux-model/peer.py"), str(self.folder),
                                  str(sdk / "python-install")]),
            "grants=" + json.dumps(GRANTS), "[plugins.maintenance]", "automatic=true", ""]))
        self.env = dict(os.environ, YUKI_BUNDLED_PLUGINS=str(declared))

    @contextmanager
    def running(self, kill=False):
        (self.folder / "ready.json").unlink(missing_ok=True)
        if not kill:
            with self.o.svc.running(environment=self.env):
                self.o.until((self.folder / "ready.json").exists)
                yield
            return
        server = subprocess.Popen([*self.o.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True, env=self.env)
        try:
            self.ctx.equal("owner of the interrupted run listening", json.loads(server.stdout.readline())["status"], "ready")
            self.o.until((self.folder / "ready.json").exists)
            yield
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()

    def submit(self, method, params):
        self.sent += 1
        path = self.folder / f"job-{self.sent}.tmp"
        path.write_text(json.dumps(dict(method=method, params=params)))
        path.replace(self.folder / f"job-{self.sent}.json")
        return self.folder / f"reply-job-{self.sent}.json"

    def reply(self, path):
        self.o.until(path.exists)
        return read_json(path)

    def host(self, method, **params):
        found = self.reply(self.submit("maintenance.upkeep." + method, params))
        if "result" not in found:
            raise AssertionError((method, found))
        return found["result"]

    def refused(self, method, **params):
        return "result" not in self.reply(self.submit("maintenance.upkeep." + method, params))

    def ask(self, item):
        schema = dict(type="object", properties=dict(actions=dict(type="array", items=dict(type="object"))),
                      required=["actions"])
        return self.submit("llm.complete", dict(origin=item["origin"], call_id=item["call_id"], route=item["route"],
            purpose=item["purpose"], text="", context=["group these"],
            task=dict(mode="function_tool", schema=schema, validation_retries=0)))

    def say(self, text, group=None):
        return self.o.human(text, group)

    def answer(self, event):
        found = self.o.until(lambda: self.o.rows(
            "SELECT o.payload FROM memory_command_events c JOIN operations o ON o.namespace=c.execution"
            " AND o.operation_id='memory-reply:'||c.event WHERE c.event=? AND o.target='send'", event))
        return json.loads(found[0][0])["text"]

    def command(self, text):
        return self.answer(self.say(PREFIX + text))

    def run(self, identity):
        return self.o.rows("SELECT state,phase,calls FROM memory_upkeep_runs WHERE id=?", identity)[0]

    def facts(self):
        return self.o.rows("SELECT f.number,s.status FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id ORDER BY f.number")


def seed(o, event):
    """Memories an extraction would have made of one private message."""
    with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db:
        entry, = db.execute("SELECT entry_id FROM events WHERE id=?", (event,)).fetchone()
        db.execute("INSERT INTO executions(id,source,original_actor,state) VALUES('night-seed',?,?,'completed')", (event, o.actor))
        rows = [(f"{key}-{n}", key, body) for key, *bodies in (*PAIRS, APART) for n, body in enumerate(bodies)]
        for name, key, body in [*rows, ("past", "visit", "stays until yesterday")]:
            db.execute("INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status)"
                       " VALUES(?,'person',?,'subject',?,'night-seed','active')", (name, o.actor, key))
            db.execute("INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,0.8,'night-seed')", (name, body))
            db.execute("INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode,valid_until)"
                       " VALUES(?,'preference','preference',3,?,?)",
                       (name, "temporary" if name == "past" else "persistent", "2020-01-01T00:00:00Z" if name == "past" else None))
            db.execute("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)"
                       " VALUES(?,'event',?,?,?,?,'night-seed',?,'a talk')", (name, str(event), "v" + name, entry, o.actor, event))
        db.commit()


def merged(wire):
    """The model joins what it is shown."""
    raw, answer = wire
    body = json.loads(raw)
    data, _ = json.JSONDecoder().raw_decode(body["messages"][-1]["content"])
    refs = [row["ref"] for row in data["memories"]]
    done = dict(actions=[dict(operation="merge", source_refs=refs, anchor_ref=refs[0])])
    answer.put((dict(choices=[dict(index=0, finish_reason="tool_calls", message=dict(role="assistant", content=None, tool_calls=[
        dict(id="call-1", type="function", function=dict(name=body["tools"][0]["function"]["name"], arguments=json.dumps(done)))]))],
        usage=dict(prompt_tokens=9, completion_tokens=3, total_tokens=12)), 0))
    return data


def run(ctx, sdk):
    night = Night(ctx, sdk)
    o, equal, check = night.o, ctx.equal, ctx.check
    with Recorder() as model:
        with night.running():
            event = o.op("ingress", "record", json.dumps(dict(source="night-talk", account=o.user["account"],
                bot_stage=o.bot["assignment"], occurred=50, observed=50, kind="message",
                segments=[dict(type="text", text="a talk")])), name="a talk is recorded")["event"]
            check("a member may not steer the night", "只限超级管理员" in night.command("dream plan"))
            equal("a refused member started no run", o.rows("SELECT count(*) FROM memory_upkeep_runs"), [(0,)])
            o.op("person", "set-admin", o.actor, "true")
        seed(o, event)
        o.config(model)
        with night.running():
            local(ctx, night)
            asked = night.say(PREFIX + "dream plan")
            opened = lambda: night.host("open", kind="dream", asked=True)
            identity = o.until(lambda: opened()["run"])
            equal("a plan waits for its groups before it is answered",
                  o.rows("SELECT state FROM chat_commands WHERE event=?", asked), [("pending",)])
            page = night.host("candidates", run=identity)
            pairs = [[left, right] for part in page["partitions"] for left, right, _ in part["pairs"]]
            equal("each subject is one group", len(pairs), 3)
            night.host("queue", run=identity, clusters=pairs, reviewed=[])
            text = night.answer(asked)
            check("the plan says what starting it may cost", identity in text and "候选簇 3，预计最多调用 6 次" in text)
            equal("a plan asks nothing by itself", (night.host("next", run=identity), model.wires.empty()),
                  (dict(item=None, phase="planned"), True))
            groups = [n for n, in o.rows("SELECT number FROM memory_upkeep_items WHERE run=? ORDER BY ordinal", identity)]

            before = night.facts()
            asked = night.say(PREFIX + f"dream preview {identity} {groups[0]}")
            o.until(lambda: opened()["run"])
            item = night.host("next", run=identity)["item"]
            call = night.ask(item)
            shown = merged(model.receive())
            check("the preview's one call was answered", "result" in night.reply(call))
            equal("a preview leaves its item open", night.host("settle", item=item["id"])["state"], "open")
            text = night.answer(asked)
            check("a preview shows the change and says that nothing is written", "尚未写入" in text and "merge" in text)
            equal("a preview changes no memory", night.facts(), before)
            equal("the same preview is read again", night.command(f"dream preview {identity} {groups[0]}"), text)
            group = night.answer(night.say(PREFIX + f"dream preview {identity} {groups[1]}", group="700"))
            check("a preview is not shown in a group", "尚未写入" not in group)
            equal("one call was made for the preview", (night.run(identity)[2], model.wires.empty()), (1, True))

            check("the plan starts", night.command(f"dream start {identity}").startswith(f"Dream 任务 {identity} 已进入 running。"))
            again = night.host("next", run=identity)["item"]
            equal("starting asks under the preview's own key", (again["id"], again["call_id"]), (item["id"], item["call_id"]))
            check("the preview's answer is used", "result" in night.reply(night.ask(again)) and model.wires.empty())
            equal("the shown change is applied", night.host("settle", item=item["id"])["state"], "applied")
            joined = lambda rows: [state for _, state in rows].count("superseded")
            equal("one source was joined", joined(night.facts()), joined(before) + 1)

            second = night.host("next", run=identity)["item"]
            equal("a run is cancelled", night.command(f"dream cancel {identity}"), "Dream 任务已取消。")
            check("a cancelled run lets no further call leave", "result" not in night.reply(night.ask(second)) and model.wires.empty())
            check("a cancelled run gives the plugin nothing", night.refused("next", run=identity) and opened()["run"] is None)
            check("a cancelled run is not cancelled twice", "不能取消" in night.command(f"dream cancel {identity}"))
        with night.running(kill=True):
            equal("a restart leaves a cancelled run cancelled", night.run(identity)[0], "cancelled")
            check("a cancelled run goes on", "running" in night.command(f"dream resume {identity}"))
            third = night.host("next", run=identity)["item"]
            equal("the open item is the same one", third["id"], second["id"])
            night.ask(third)
            lost, hanging = model.receive()
        hanging.put(None)
        with night.running():
            until = time.monotonic() + 12
            while (state := night.host("settle", item=third["id"]))["state"] == "open" and time.monotonic() < until:
                time.sleep(.05)
            equal("nobody knows what became of the interrupted call", (state["state"], state["reason"]), ("failed", "reply_unknown"))
            last = night.host("next", run=identity)["item"]
            call = night.ask(last)
            wire = model.receive()
            check("the interrupted call is not sent again", wire[0] != lost)
            merged(wire)
            check("the last group was answered", "result" in night.reply(call))
            equal("the last group is applied", night.host("settle", item=last["id"])["state"], "applied")
            while (found := night.host("next", run=identity))["item"] is not None:
                night.host("settle", item=found["item"]["id"], abandon=True)
            night.host("finish", run=identity)
            equal("a run with an unknown call is not complete", night.run(identity)[0], "partial_failed")
            text = night.command(f"dream status {identity}")
            check("the status counts what is unknown", "结果未知 1" in text)
            sent = night.run(identity)[2]
            night.command(f"dream retry {identity}")
            equal("an unknown call is never bought again", (night.run(identity)[2], model.wires.empty(),
                o.rows("SELECT state,reason FROM memory_upkeep_items WHERE id=?", third["id"])), (sent, True, [("failed", "reply_unknown")]))
            if night.run(identity)[0] == "running":
                night.command(f"dream cancel {identity}")
            text = night.command(f"dream show {identity}")
            check("a run is shown by numbers and never by its text", "operation " in text
                  and not any(body in text for _, *bodies in PAIRS for body in bodies))

            newest, oldest = [n for n, in o.rows("SELECT o.id FROM memory_upkeep_operations o ORDER BY o.id DESC")]
            equal("one operation is taken back", night.command(f"dream rollback operation {newest}"), "Dream operation 已回滚。")
            check("an operation is taken back once", "已经回滚过" in night.command(f"dream rollback operation {newest}"))
            kept, = o.rows("SELECT f.id FROM memory_equivalences q JOIN memory_facts f ON f.id=q.target"
                           " WHERE q.execution IN(SELECT execution FROM memory_upkeep_items)")[0]
            night.command(f"update {kept} drinks black tea")
            standing = night.facts()
            text = night.command(f"dream rollback run {identity}")
            check("a rollback stops where a later change rests on it", f"停在 operation {oldest}" in text and "后来又变了" in text)
            equal("a stopped rollback changes nothing more", night.facts(), standing)
        ctx.write("night-commands.json", dict(shown=shown, run=night.run(identity), facts=night.facts(),
                                              items=o.rows("SELECT kind,state,reason,sent FROM memory_upkeep_items ORDER BY number")))


def local(ctx, night):
    """What needs no plugin and no model."""
    o, equal, check = night.o, ctx.equal, ctx.check
    numbers = {name: number for number, name in o.rows("SELECT number,id FROM memory_facts")}
    equal("what is past its end goes out of use", night.command("maintenance run"), "记忆生命周期维护完成，更新 1 条事实。")
    equal("maintenance finds nothing the second time", night.command("maintenance run"), "记忆生命周期维护完成，更新 0 条事实。")
    active, = o.rows("SELECT count(*) FROM memory_facts WHERE status='active'")[0]
    equal("the index is written again from the memories", night.command("index rebuild"),
          f"记忆索引已重建：事实 {active}，索引 {active}，缺失 0，孤儿 0。")
    left, right = numbers["chess-0"], numbers["chess-1"]
    with_other = night.command(f"merge {left} {left}")
    check("a memory is not joined to itself", "自己" in with_other)
    settled = night.command(f"resolve {left} {right}")
    check("a contradiction is settled", "失效 1 条" in settled)
    equal("the other side is out of use", dict(night.facts())[right], "retracted")
    night.command(f"restore {right}")
    equal("what was settled can be taken back", dict(night.facts())[right], "active")
    given = o.rows("SELECT count(*) FROM memory_evidence")[0][0]
    check("two memories are joined", f"已合并到事实 #{left}" in night.command(f"merge {right} {left}"))
    equal("the joined memory keeps its history", (dict(night.facts())[right],
          o.rows("SELECT count(*) FROM memory_versions WHERE fact='chess-1' AND body IS NOT NULL")[0][0] > 0), ("superseded", True))
    check("the evidence of both is kept", o.rows("SELECT count(*) FROM memory_evidence")[0][0] > given)
    check("a joined memory is not joined again", "不能合并" in night.command(f"merge {right} {left}"))


def vectors(ctx):
    """Asking for every vector again costs money and says so first; dropping old ones leaves those in use."""
    o = Owner(ctx, "vector-commands", 67)
    equal, check = ctx.equal, ctx.check
    old = "a" * 64
    covered = lambda: o.rows("SELECT profile,count(*) FROM fact_vectors GROUP BY profile ORDER BY profile")

    def answer(event):
        found = o.until(lambda: o.rows(
            "SELECT o.payload FROM memory_command_events c JOIN operations o ON o.namespace=c.execution"
            " AND o.operation_id='memory-reply:'||c.event WHERE c.event=? AND o.target='send'", event))
        return json.loads(found[0][0])["text"]

    def command(text):
        event = o.human(text)
        return event, answer(event)

    with o.svc.running():
        event = o.op("ingress", "record", json.dumps(dict(source="vector-talk", account=o.user["account"],
            bot_stage=o.bot["assignment"], occurred=50, observed=50, kind="message",
            segments=[dict(type="text", text="a talk")])), name="a talk is recorded")["event"]
        o.op("person", "set-admin", o.actor, "true")
    seed(o, event)
    active, = o.rows("SELECT count(*) FROM memory_facts")[0]
    with Recorder("/v1/embeddings") as peer:
        (o.svc.data / "yuki.toml").write_text('format_version=1\nlisten="127.0.0.1:0"\n[memory]\nmode="hybrid"\n'
            '[memory.embedding]\nprovider="openai_compatible"\nmodel="night"\ndimensions=2\n'
            f'base_url="{peer.url.removesuffix("/embeddings")}"\n')
        bought = []

        def fill():
            """Answer the worker's requests until every memory has its vector."""
            until = time.monotonic() + 40
            while dict(covered()).get(current, 0) < active:
                if time.monotonic() > until:
                    raise AssertionError(covered())
                try:
                    raw, reply = peer.receive(timeout=1)
                except queue.Empty:
                    continue
                texts = json.loads(raw)["input"]
                bought.append(len(texts))
                reply.put((dict(data=[dict(index=n, embedding=[1, 0]) for n in range(len(texts))], usage=dict(prompt_tokens=3)), 0))

        with o.svc.running():
            current = o.op("memory", "vector-status")["profile"]
            fill()
            first = sum(bought)
            equal("each memory's vector is bought once", first, active)
            number, text = command(PREFIX + "embedding rebuild")
            check("a rebuild says what it costs and waits", f"为 {active} 条记忆重新请求" in text and "付费" in text
                  and text.endswith(f"请单独回复“确认 {number}”后执行。"))
            equal("nothing is dropped or sent before the second message", (dict(covered())[current], peer.wires.empty()), (active, True))
            _, text = command(f"确认 {number}")
            check("the second message queues every memory", f"重新排队 {active} 条" in text)
            fill()
            equal("the rebuild buys each vector once", sum(bought) - first, active)
        with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db:
            db.execute("INSERT INTO fact_vectors SELECT fact,?,purpose,dimension,content_hash,revision,vector FROM fact_vectors WHERE profile=?", (old, current))
            db.commit()
        with o.svc.running():
            _, text = command(PREFIX + "embedding purge-old")
            equal("old vectors are dropped", text, "已清理 1 个非当前 Embedding Profile。")
            equal("the vectors in use stay", covered(), [(current, active)])
            _, text = command(PREFIX + "embedding purge-old")
            equal("there is nothing old the second time", text, "已清理 0 个非当前 Embedding Profile。")
            check("dropping old vectors buys nothing", peer.wires.empty())
