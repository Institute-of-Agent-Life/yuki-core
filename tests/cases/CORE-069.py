"""P4 person profiles: public and private profiles, their versions and topics, the group member lists Dream
picks, and search_memory(fact_id) evidence that never leaks a hidden row.

Every fact is written by the owner's memory writer inside an original Main execution; every profile only through
the authorized control methods memory.profile.* or a Dream run's proposals, both applied by the single writer.
The model is a loopback recorder: no paid call, no real chat data. A plugin holds one real /manage command so the
profile methods can be called as an ordinary person and as a superuser. The owner's stdout and stderr go to a file
this case reads for the log check.
"""

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.harness.control_config import wait
from tests.harness import outcome, profile_nodes
from tests.peers.chat.recorder import Recorder

TABLES = ["memory_profile_versions", "memory_profiles", "memory_prompt_members", "memory_space_members"]
REVIEW = "tests/fixtures/CORE-069/domain-source-review.json"
# Dream and profile controls use the canonical space. Ingress still receives the bare QQ number.
GROUP, GROUP2, GROUP3 = (
    json.dumps(["qq", "compact", native], separators=(",", ":"))
    for native in ("3069", "3070", "3071")
)


def pid(n):
    return "00000000-0000-4000-8000-0000000000%02d" % n


A = pid(22)  # the Owner harness's own person; an administrator here
B, C, D, E, F, H, B2, Z = (pid(n) for n in range(31, 39))
NAMES = {B: "Bea", C: "Cai", D: "Dov", E: "Eli", F: "Fay", H: "Hal", B2: "Bix", Z: "Zed"}
UIDS = {B: "301", C: "302", D: "303", E: "304", F: "305", H: "306", B2: "307", Z: "308"}
HIDDEN_QUOTE = "她其实想换工作"
HIDDEN_TEXT = "Bea私下跟我说她其实想换工作。"


def run(ctx):
    review = source_review(ctx)
    o = Owner(ctx, "profiles", 67)
    tables = [r[0] for r in o.rows("SELECT name FROM sqlite_master WHERE type='table' AND name IN (%s) ORDER BY name"
                                   % ",".join("?" * len(TABLES)), *TABLES)]
    ctx.equal("the reader adds the profile, version and member list tables", tables, TABLES)
    ctx.equal("each Dream run records the event mark its member window ends at",
              [r[1] for r in o.rows("SELECT * FROM pragma_table_info('memory_dream_runs') WHERE name='events'")],
              ["events"])
    s = Scene(ctx, o)
    with Recorder() as model:
        s.model = model
        plugin = s.plugin()
        o.config(model, "root_tool_calls=96\n")
        try:
            s.start()
            s.people()
            authority = authorized_cli(ctx, s, plugin)
            chat(ctx, s)
            visibility = stand_in(ctx, s)
            visibility["group"] = group_members(ctx, s)
            redaction = lookup(ctx, s)
            visibility["merge"] = merged(ctx, s)
            visibility["tool_reads"] = tool_reads(ctx, s)
            s.op("host", "enable", "profile.fixture", "false")
            history = versions(ctx, s)
            history["signatures"] = signatures(ctx, s)
            history["pins"] = pins(ctx, s)
            history["chained"] = chained(ctx, s)
            history["window"] = window(ctx, s)
            history["resumed"] = resumed(ctx, s)
            history["shapes"] = shapes(ctx, s)
            history["receipts"] = receipts(ctx, s)
            history["erasure"] = erased(ctx, s)
            history["selection"] = partial_topics(ctx, s)
            s.stop()
        finally:
            s.end()
    profile_nodes.run(ctx, Scene)
    visibility["authority"] = authority
    ctx.write("profile-history-topics.json", history)
    ctx.write("fact-evidence-redaction.json", redaction)
    ctx.write("domain-source-review.json", review)
    visibility["paid_calls"] = 0
    return visibility


class Scene:
    def __init__(self, ctx, o):
        self.ctx, self.o, self.keys, self.requests, self.acct = ctx, o, 0, 0, {}
        self.log = ctx.working / "owner.log"
        self.serial = 0  # the plugin's own JSON-RPC request IDs

    def op(self, *args):
        return self.o.op(*args)

    def plugin(self):
        """One real /manage command, and one model tool whose tool.call handle the case holds while it reads."""
        folder = self.folder = self.ctx.working / "profile-plugin"
        folder.mkdir()
        args = [str(self.ctx.root / "tests/peers/control/invocation.py"), str(folder), str(self.ctx.root / "sdk/python")]
        with (self.o.svc.data / "yuki.toml").open("a") as cfg:
            cfg.write('\n[[plugins]]\nid="profile.fixture"\nnamespace="profile.fixture"\nprogram=' + json.dumps(sys.executable)
                      + "\nargs=" + json.dumps(args)
                      + '\ngrants=["command.invoke","control.invoke","tool.call"]\ncommands=["/manage"]\n'
                      + '[[plugins.tools]]\nname="profile_probe"\ndescription="Reads profiles"\ncacheable=false\n'
                      + 'parallel_read=false\nschema={type="object"}\n')
        return folder

    def rpc(self, method, action, args, handle):
        """One control call the plugin makes on an invocation handle, and the host's answer."""
        self.serial += 1
        n = self.serial
        params = {"handle": handle, "method": action, "args" if method == "control.read" else "body": args}
        frame = self.folder / ("request-%d.json" % n)
        stage = frame.with_suffix(".tmp")
        stage.write_text(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}), encoding="utf-8")
        stage.replace(frame)
        return wait(lambda: json.loads((self.folder / ("response-%d.json" % n)).read_bytes()))

    def tool_call(self, t, id):
        """The model calls profile_probe in turn t; the plugin holds the call. Its handle and call ID."""
        reply(t["q"], calls=[call(id, "profile_probe", {})])
        held = wait(lambda: json.loads((self.folder / "tool.json").read_text()))
        (self.folder / "tool.json").unlink()
        return held["params"]["handle"], held["id"]

    def answer_tool(self, t, id):
        """The plugin answers the held call; the model's next request carries the result."""
        stage = self.folder / "reply.tmp"
        stage.write_text(json.dumps({"jsonrpc": "2.0", "id": id, "result": {"ok": True, "data": {"probed": True}}}))
        stage.replace(self.folder / "reply.json")
        t["wire"], t["q"] = self.o.wire(self.model)
        self.requests += 1

    def start(self):
        """The owner, as Service.running starts it, with its stdout after the boot line and its stderr kept. It
        starts inside the try whose end() stops it, so a boot that fails after the process began ends it too."""
        svc = self.o.svc
        self.drain = None
        self.out = self.log.open("a", encoding="utf-8")
        self.server = subprocess.Popen([*svc.checked_argv(), "run"], stdout=subprocess.PIPE, stderr=self.out, text=True)
        boot = json.loads(self.server.stdout.readline())
        self.ctx.equal("owner listening", boot["status"], "ready")
        svc.address = boot["listen"]

        def drain(stream, sink):
            for line in stream:
                sink.write(line)
                sink.flush()
        self.drain = threading.Thread(target=drain, args=(self.server.stdout, self.out), daemon=True)
        self.drain.start()

    def stop(self):
        self.o.svc.command("operator", "shutdown")
        self.ctx.equal("owner shutdown", self.server.wait(timeout=10), 0)
        self.close()

    def end(self):
        """A failed case, or a failed start, still ends the owner it started, as Service.running does, and closes
        its pipe and log: an orphan keeps the shared build output open after the case's data folder is gone."""
        server = getattr(self, "server", None)
        if server is not None and server.poll() is None:
            server.kill()
            server.wait(timeout=10)
        self.close()

    def close(self):
        if getattr(self, "drain", None) is not None:
            self.drain.join(timeout=10)
        if getattr(self, "server", None) is not None and self.server.stdout is not None:
            self.server.stdout.close()
        if getattr(self, "out", None) is not None:
            self.out.close()

    def logged(self):
        return self.log.read_bytes().decode("utf-8", "replace")

    def people(self):
        o = self.o
        o.op("person", "set-admin", A, "true")
        for who in [B, C, D, E, F, H, B2, Z]:
            o.op("person", "create", who, "--name", NAMES[who])
            self.acct[who] = o.op("account", "open", "qq", "compact", UIDS[who], 1, "--person", who, "--start", 1)
        self.acct[A] = o.user

    def send(self, text, group=None, who=A):
        o = self.o
        o.seq += 1
        frame = {"source": "profiles-" + str(o.seq), "account": self.acct[who]["account"], "bot_stage": o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": 100 * o.seq, "observed": 100 * o.seq,
                 "segments": [{"type": "text", "text": text}]}
        if group:
            frame["space"] = json.loads(group)[2]
        return o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), "--accept")["event"]

    def turn(self, text, group=None, who=A):
        event = self.send(text, group, who)
        wire, q = self.o.wire(self.model)
        self.requests += 1
        execution = self.o.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
        return {"event": event, "execution": execution, "wire": wire, "q": q, "text": text, "who": who}

    def done(self, t):
        reply(t["q"], "NO_REPLY")
        self.o.finished(t["event"])

    def tool(self, t, id, name, args):
        """One tool call in turn t: the result the model is shown next, as JSON."""
        reply(t["q"], calls=[call(id, name, args)])
        t["wire"], t["q"] = self.o.wire(self.model)
        self.requests += 1
        return json.loads(next(m["content"] for m in t["wire"]["messages"] if m.get("tool_call_id") == id))

    def fact(self, t, about, body, evidence=None, admin=False):
        """A person fact written by the turn's own speaker; evidence defaults to the turn's own message."""
        self.keys += 1
        key = "profiles-%d" % self.keys
        edit = {"action": "add", "subject": {"kind": "person", "person": about, "space": None, "visibility": None,
                                             "entry": None},
                "fact_key": key, "body": body, "metadata": {"kind": "fact"},
                "evidence": evidence or [{"kind": "event", "id": t["event"], "quote": t["text"]}]}
        fid = self.o.op("memory", "edit", t["execution"], t["who"], key, json.dumps(edit, ensure_ascii=False),
                        *(["--admin"] if admin else []))["fact"]
        return self.o.rows("SELECT number FROM memory_facts WHERE id=?", fid)[0][0]

    def retract(self, t, number):
        o = self.o
        fid = o.rows("SELECT id FROM memory_facts WHERE number=?", number)[0][0]
        read = o.op("memory", "read", t["execution"], t["who"], "--fact", fid)["items"][0]
        o.op("memory", "edit", t["execution"], t["who"], "retract-%d" % number,
             json.dumps({"action": "retract", "fact": fid, "revision": read["revision"], "proof": read["proof"]}))

    def read(self, method, args):
        return self.o.op("control", "read", method, json.dumps(args, ensure_ascii=False))

    def write(self, method, body):
        self.keys += 1
        body = {"request_id": "00000000-0000-4069-8000-%012d" % self.keys, **self.signed(method, body)}
        return self.o.op("control", "write", method, json.dumps(body, ensure_ascii=False))

    def signed(self, method, body):
        """An owner's apply as the owner makes it: it reads the profile first and carries the signature it read.
        A merged account shows none; its apply is refused before the signature is compared."""
        if method != "memory.profile.apply" or "signature" in body:
            return body
        shown = self.read("memory.profile.show", {"person_id": body["person_id"], "audience": body["audience"]})
        return {**body, "signature": (shown["available"] or {"signature": "0" * 64})["signature"]}

    def request(self):
        self.keys += 1
        return "00000000-0000-4069-8000-%012d" % self.keys

    def apply_body(self, who, audience, version, entries, topics, reason="owner edit"):
        """An owner's apply under a new request ID, with the signature it read."""
        return self.signed("memory.profile.apply", {
            "request_id": self.request(), "person_id": who, "audience": audience, "expected_version": version,
            "entries": entries, "topics": topics, "reason": reason})

    def attempt(self, *args):
        """One operator command whose outcome the caller asserts: (accepted, its result or its error text)."""
        done = subprocess.run([*self.o.svc.checked_argv(), "operator", *map(str, args)], capture_output=True,
                              text=True, timeout=20)
        return (done.returncode == 0, json.loads(done.stdout) if done.returncode == 0 else done.stderr.strip())

    def sql(self, *statements):
        """Raw writes, as an older writer or a stepped clock leaves the store."""
        with closing(sqlite3.connect(self.o.svc.data / "core.sqlite")) as db:
            for statement, args in statements:
                db.execute(statement, args)
            db.commit()

    def refused(self, name, method, body):
        self.keys += 1
        body = {"request_id": "00000000-0000-4069-8000-%012d" % self.keys, **self.signed(method, body)}
        return self.o.svc.command("operator", "control", "write", method, json.dumps(body, ensure_ascii=False),
                                  accepted=False, name=name)

    def mem(self, *args):
        return self.o.op("memory", *args)

    def stage(self, run, proposals):
        return self.mem("dream", "stage", run, json.dumps({"profiles": proposals}, ensure_ascii=False))

    def finish(self, run, status="completed"):
        return self.mem("dream", "finish", run, json.dumps({"status": status}))


def entry(section, text, *facts):
    return {"section": section, "text": text, "fact_ids": list(facts)}


def topic(text, *facts):
    return {"text": text, "fact_ids": list(facts)}


def system(wire):
    return wire["messages"][0]["content"]


def block(text, title):
    """The lines of one resident section, from its title to the next bracketed title."""
    lines = text.split("\n")
    if title not in lines:
        return None
    out = []
    for line in lines[lines.index(title) + 1:]:
        if line.startswith("[") or not line.strip():
            break
        out.append(line)
    return out


def memory(result):
    """The one memory a search_memory(fact_id) call returns."""
    (row,) = result["memories"]
    return row


def walk(value, key=None):
    """Every (key, value) of a JSON value, opening strings that hold JSON as a provider or receipt nests it."""
    if isinstance(value, str) and value[:1] in "[{":
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, dict):
        for k, v in value.items():
            yield from walk(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v, key)
    else:
        yield key, value


def authorized_cli(ctx, s, folder):
    """The profile CLI is the control methods: an invoking person without the memory capabilities is refused,
    the same call succeeds once the person is a superuser, and a revoked role is refused again."""
    wait(lambda: (folder / "ready").exists())
    s.send("/manage profiles", who=Z)
    handle = wait(lambda: json.loads((folder / "command.json").read_text()))["params"]["handle"]

    def rpc(method, action, args):
        return s.rpc(method, action, args, handle)

    show = {"person_id": B, "audience": "private", "content": True}
    lock = {"request_id": "00000000-0000-4069-8000-100000000001", "person_id": B, "audience": "private"}
    members = {"space": GROUP}
    denied = [rpc("control.read", "memory.profile.show", show), rpc("control.read", "memory.profile.members", members),
              rpc("control.write", "memory.profile.lock", lock)]
    ctx.check("an ordinary person cannot read profile content or lists, or lock a profile, through the profile CLI",
              all("error" in r and "result" not in r for r in denied))
    ctx.equal("a refused profile write leaves no profile row",
              s.o.rows("SELECT count(*) FROM memory_profiles"), [(0,)])
    s.op("person", "set-admin", Z, "true")
    shown = rpc("control.read", "memory.profile.show", show)
    ctx.equal("a superuser reads the same profile through the same CLI",
              {k: shown.get("result", {}).get(k) for k in ("person_id", "audience", "version", "locked", "entries")},
              {"person_id": B, "audience": "private", "version": 0, "locked": False, "entries": []})
    s.op("person", "set-admin", Z, "false")
    again = rpc("control.read", "memory.profile.show", show)
    ctx.check("a revoked superuser is refused again", "error" in again and "result" not in again)
    return {"refused_as_user": [r["error"].get("message", r["error"].get("code")) if isinstance(r["error"], dict)
                                else r["error"] for r in denied],
            "allowed_as_superuser": True, "refused_after_revoke": True}


def chat(ctx, s):
    """One Dream run marks the window's start; then the group talks, and three private chats."""
    first = s.mem("dream", "begin")
    s.finish(first["run"])
    s.facts = {}
    f = s.facts
    t = s.turn("大家好，我是Ann。", GROUP, A)
    s.done(t)
    t = s.gB1 = s.turn("我在读书会负责借书，也喜欢爬山。", GROUP, B)
    f["p1"], f["p2"] = s.fact(t, B, "在读书会负责借书"), s.fact(t, B, "喜欢爬山")
    s.done(t)
    t = s.turn("我负责给读书会订场地。", GROUP, C)
    f["c1"] = s.fact(t, C, "负责给读书会订场地")
    s.done(t)
    t = s.gB2 = s.turn("我做事习惯先列清单，周末常去拍鸟。", GROUP, B)
    f["p3"], f["p4"] = s.fact(t, B, "做事习惯先列清单"), s.fact(t, B, "周末常去拍鸟")
    s.done(t)
    s.done(s.turn("我是新来的。", GROUP, D))
    t = s.turn("我喜欢做木工。", GROUP, E)
    f["e1"] = s.fact(t, E, "喜欢做木工")
    s.done(t)
    t = s.gB3 = s.turn("我和Cai是同事，爱喝乌龙茶，说话比较直。", GROUP, B)
    f["p5"], f["p6"], f["p7"] = s.fact(t, B, "和Cai是同事"), s.fact(t, B, "爱喝乌龙茶"), s.fact(t, B, "说话比较直")
    s.done(t)
    for text, who in [("我也来了。", C), ("周四见。", C), ("好的。", D), ("收到。", E), ("我是Fay。", F), ("明天见。", F)]:
        s.done(s.turn(text, GROUP, who))
    t = s.turn("我会弹吉他。", GROUP, H)
    f["h1"] = s.fact(t, H, "会弹吉他")
    s.done(t)
    s.done(s.turn("这边也有人吗？", GROUP2, A))
    t = s.g2B = s.turn("我在考虑换个工作环境。", GROUP2, B)
    s.done(t)
    t = s.pB = s.turn("我最近在准备考研，压力有点大。", None, B)
    f["q1"], f["q2"] = s.fact(t, B, "在准备考研"), s.fact(t, B, "最近压力有点大")
    s.done(t)
    # A fact about Bea with three evidence rows: Bea's messages in two groups, and Ann's own private chat.
    t = s.pA = s.turn(HIDDEN_TEXT, None, A)
    f["m1"] = s.fact(t, B, "考虑换工作", admin=True,
                     evidence=[{"kind": "event", "id": s.gB1["event"], "quote": "在读书会负责借书"},
                               {"kind": "event", "id": s.g2B["event"], "quote": "考虑换个工作环境"},
                               {"kind": "event", "id": t["event"], "quote": HIDDEN_QUOTE}])
    s.done(t)
    t = s.pB2 = s.turn("我养了一只猫。", None, B2)
    f["b2"] = s.fact(t, B2, "养了一只猫")
    s.done(t)
    # Bix, another person until Bix is merged into Bea, says in the group and then privately that Bea is learning
    # to drive: a fact about Bea with Bea's group message and Bix's private chat behind it.
    s.done(s.turn("大家好。", GROUP, B2))
    s.op("person", "set-admin", B2, "true")
    t = s.pBix = s.turn("听说Bea最近在学车。", None, B2)
    f["m3"] = s.fact(t, B, "最近在学车", admin=True,
                     evidence=[{"kind": "event", "id": s.gB1["event"], "quote": "也喜欢爬山"},
                               {"kind": "event", "id": t["event"], "quote": "Bea最近在学车"}])
    s.op("person", "set-admin", B2, "false")
    s.done(t)
    ctx.equal("the facts the scene stands on were all written", len(f), 15)


def stand_in(ctx, s):
    """Fail 1: one person's public and private profiles never stand in for each other, in either direction."""
    f = s.facts
    run = s.mem("dream", "begin")
    due = {(d["person_id"], d["audience"]): d["facts"] for d in run["profiles"]["due"]}
    ctx.equal("Dream's inputs: a public set of group-evidenced facts and a private set of own-private ones,"
              " never a fact with another person's private evidence",
              {k: due.get(k) for k in [(B, "public"), (B, "private")]},
              {(B, "public"): [f[k] for k in ["p1", "p2", "p3", "p4", "p5", "p6", "p7"]],
               (B, "private"): [f["q1"], f["q2"]]})
    ctx.check("a fact with another person's private evidence is in neither of the person's sets",
              all(f[k] not in facts for k in ("m1", "m3") for facts in due.values()))
    ctx.equal("the group's members are picked from the window: top five by messages, ties by person ID",
              run["profiles"]["members"], {GROUP: [B, C, D, E, F], GROUP2: [A, B]})
    s.finish(run["run"])
    listed = s.read("memory.profile.members", {"space": GROUP})
    ctx.equal("Dream's finish publishes the list it picked", [listed["members"], listed["source"]],
              [[B, C, D, E, F], "dream"])

    def apply(who, audience, entries, topics, version=0):
        return s.write("memory.profile.apply", {"person_id": who, "audience": audience, "expected_version": version,
                                                "entries": entries, "topics": topics, "reason": "owner edit"})
    for name, audience, entries, topics in [
            ("a private-only fact never enters the public profile", "public", [entry("身份", "在准备考研", f["q1"])], []),
            ("a group-evidenced fact never enters the private profile", "private", [entry("身份", "读书会借书", f["p1"])], []),
            ("a public topic never cites a private-only fact", "public", [entry("身份", "读书会借书", f["p1"])],
             [topic("考研", f["q1"])]),
            ("a fact with another person's private evidence enters no public profile", "public",
             [entry(None, "考虑换工作", f["m1"])], []),
            ("a fact with another person's private evidence enters no private profile", "private",
             [entry(None, "考虑换工作", f["m1"])], [])]:
        refused = s.refused(name, "memory.profile.apply",
                            {"person_id": B, "audience": audience, "expected_version": 0, "entries": entries,
                             "topics": topics, "reason": "owner edit"})
        ctx.check(name + ": the refusal names the unavailable fact", "unavailable_fact" in refused)
    ctx.equal("refused writes leave no profile", s.o.rows("SELECT count(*) FROM memory_profile_versions"), [(0,)])
    private = apply(B, "private", [entry("身份", "在准备考研", f["q1"]), entry("相处", "最近压力有点大", f["q2"])],
                    [topic("考研", f["q1"])])
    ctx.equal("an owner write is version 1, locked", [private["version"], private["locked"]], [1, True])
    apply(B2, "private", [entry("兴趣", "养了一只猫", f["b2"])], [])
    g = s.turn("有人在吗？", GROUP, H)
    head = system(g["wire"])
    s.done(g)
    ctx.check("with only a private profile, the group shows nothing of the person: private never stands in",
              all(x not in head for x in ["[群成员画像]", "[对方·私聊画像]", "在准备考研", "person:" + B]))
    c = s.turn("你好。", None, C)
    ctx.check("another person's private chat never shows the private profile",
              all(x not in system(c["wire"]) for x in ["[对方·私聊画像]", "在准备考研", "考研"]))
    s.done(c)
    public = apply(B, "public", [entry("身份", "读书会借书负责人", f["p1"]), entry("兴趣", "喜欢爬山和拍鸟", f["p2"], f["p4"]),
                                 entry("做事方式", "做事先列清单", f["p3"]), entry("关系", "和Cai是同事", f["p5"]),
                                 entry("兴趣", "爱喝乌龙茶", f["p6"]), entry("相处", "说话比较直", f["p7"]),
                                 entry(None, "周末常去户外", f["p2"])],
                   [topic("读书会", f["p1"]), topic("爬山", f["p2"]), topic("拍鸟", f["p4"])])
    ctx.equal("the public profile is its own row and version line", [public["audience"], public["version"]], ["public", 1])
    apply(C, "public", [entry("身份", "负责订场地", f["c1"])], [])
    apply(E, "public", [entry("兴趣", "喜欢做木工", f["e1"])], [])
    apply(H, "public", [entry("兴趣", "会弹吉他", f["h1"])], [])
    hidden = s.turn("先看看还没发布的画像。", None, C)
    ctx.equal("the first unpublished revision contributes no private profile",
              block(system(hidden["wire"]), "[对方·公共画像]"), None)
    s.done(hidden)
    # Keep the original five members through this publication, including their order.
    s.write("memory.profile.pin", {"space": GROUP, "persons": [B, C, D, E, F]})
    pending = s.mem("dream", "begin")
    s.finish(pending["run"], "failed")
    ctx.equal("a failed run leaves the original prompt revision pending",
              s.o.rows("SELECT prompt_before_version FROM memory_profiles WHERE person=? AND audience='public'", C),
              [(0,)])
    s.finish(s.mem("dream", "begin")["run"])
    s.write("memory.profile.unpin", {"space": GROUP})
    c = s.turn("在吗？", None, C)
    head = system(c["wire"])
    s.done(c)
    ctx.equal("a person with only a public profile sees it under the public title in the private chat",
              [block(head, "[对方·公共画像]"), "[对方·私聊画像]" in head], [["- [身份] 负责订场地（fact:%d）" % f["c1"]], False])
    b = s.turn("今天好累。", None, B)
    head = system(b["wire"])
    s.done(b)
    shown_public = block(head, "[对方·公共画像]")
    shown_private = block(head, "[对方·私聊画像]")
    ctx.equal("the private chat shows the public profile whole, then the private one, each under its own title",
              [shown_public, shown_private],
              [["- [身份] 读书会借书负责人（fact:%d）" % f["p1"], "- [兴趣] 喜欢爬山和拍鸟（fact:%d,%d）" % (f["p2"], f["p4"]),
                "- [做事方式] 做事先列清单（fact:%d）" % f["p3"], "- [关系] 和Cai是同事（fact:%d）" % f["p5"],
                "- [兴趣] 爱喝乌龙茶（fact:%d）" % f["p6"], "- [相处] 说话比较直（fact:%d）" % f["p7"],
                "- 周末常去户外（fact:%d）" % f["p2"], "- 可查话题：读书会、爬山、拍鸟"],
               ["- [身份] 在准备考研（fact:%d）" % f["q1"], "- [相处] 最近压力有点大（fact:%d）" % f["q2"], "- 可查话题：考研"]])
    ctx.check("the public profile comes before the private one",
              head.index("[对方·公共画像]") < head.index("[对方·私聊画像]"))
    ctx.equal("the two profiles keep separate owners, versions and locks",
              s.o.rows("SELECT person,audience,version,locked FROM memory_profiles WHERE person=? ORDER BY audience", B),
              [(B, "private", 1, 1), (B, "public", 1, 1)])
    return {"public_lines": shown_public, "private_lines": shown_private,
            "refused": ["private-only fact in public", "group fact in private", "private-only topic in public",
                        "foreign private evidence in public", "foreign private evidence in private"],
            "text_sha256": hashlib.sha256(head.encode()).hexdigest()}


def group_members(ctx, s):
    """Fail 2: a group sees only the public subset of its selected active members: at most 5, each at most 5
    public entries, an entry whole or not at all."""
    f = s.facts
    g = s.turn("周末有活动吗？", GROUP, H)
    head = system(g["wire"])
    s.done(g)
    before = block(head, "[群成员画像]")
    ctx.equal("the group shows each listed member's first five public entries and topics, in list order",
              before,
              ["· Bea（person:%s）" % B, "- [身份] 读书会借书负责人（fact:%d）" % f["p1"],
               "- [兴趣] 喜欢爬山和拍鸟（fact:%d,%d）" % (f["p2"], f["p4"]), "- [做事方式] 做事先列清单（fact:%d）" % f["p3"],
               "- [关系] 和Cai是同事（fact:%d）" % f["p5"], "- [兴趣] 爱喝乌龙茶（fact:%d）" % f["p6"],
               "- 可查话题：读书会、爬山、拍鸟",
               "· Cai（person:%s）" % C, "- [身份] 负责订场地（fact:%d）" % f["c1"],
               "· Eli（person:%s）" % E, "- [兴趣] 喜欢做木工（fact:%d）" % f["e1"]])
    ctx.check("a person not on the list shows nothing, whatever public profile they have",
              "会弹吉他" not in head and "person:" + H not in head)
    ctx.check("the group never shows a private profile or its topics",
              all(x not in head for x in ["[对方·私聊画像]", "在准备考研", "考研"]))
    # An entry citing two facts loses one; one member is disabled; a second account of Bea's is merged into her.
    s.retract(s.gB2, f["p4"])
    s.op("person", "set-enabled", E, "false")
    s.op("person", "merge", B2, B)
    g = s.turn("还有人吗？", GROUP, H)
    after = block(system(g["wire"]), "[群成员画像]")
    ctx.equal("an entry with one failed fact goes whole, the next moves up; a failed topic goes; a disabled member"
              " goes; the name line lists every merged ID",
              after,
              ["· Bea（person:%s；同一人另有 person:%s）" % (B, B2), "- [身份] 读书会借书负责人（fact:%d）" % f["p1"],
               "- [做事方式] 做事先列清单（fact:%d）" % f["p3"], "- [关系] 和Cai是同事（fact:%d）" % f["p5"],
               "- [兴趣] 爱喝乌龙茶（fact:%d）" % f["p6"], "- [相处] 说话比较直（fact:%d）" % f["p7"],
               "- 可查话题：读书会、爬山",
               "· Cai（person:%s）" % C, "- [身份] 负责订场地（fact:%d）" % f["c1"]])
    ctx.check("no part of the failed entry is shown", "喜欢爬山和拍鸟" not in system(g["wire"]))
    members = [line for line in after if line.startswith("· ")]
    ctx.check("at most five members, each with at most five entries",
              len(members) <= 5 and all(n <= 5 for n in entry_counts(after)))
    s.done(g)
    return {"before": before, "after": after, "listed": [B, C, D, E, F]}


def entry_counts(lines):
    counts = []
    for line in lines:
        if line.startswith("· "):
            counts.append(0)
        elif line.startswith("- ") and not line.startswith("- 可查话题："):
            counts[-1] += 1
    return counts


def lookup(ctx, s):
    """Fail 3: search_memory(fact_id) on a visible fact with private evidence returns only the visible excerpts
    and the hidden count: no hidden evidence ID, author or text in the reply, the trace or the logs. The hidden row's
    own author asks, in the group: the store would let Ann read that row, so only the group's rule keeps it out."""
    f = s.facts
    hidden_event = s.pA["event"]
    groups = [{"event_id": s.gB1["event"], "excerpt": "在读书会负责借书"},
              {"event_id": s.g2B["event"], "excerpt": "考虑换个工作环境"}]
    mark = len(s.log.read_bytes())
    g = s.turn("我之前说的那件事你还记得吗？", GROUP, A)
    found = s.tool(g, "read-m1", "search_memory", {"fact_id": f["m1"]})
    mixed = s.tool(g, "read-mixed", "search_memory", {"fact_id": f["m1"], "query": "工作"})
    s.done(g)
    # Read once the turn has completed, so every line the turn wrote is in.
    logs = s.log.read_bytes()[mark:].decode("utf-8", "replace")
    group = {k: memory(found).get(k) for k in ("fact_id", "content", "evidence", "evidence_hidden")}
    ctx.equal("in the group the read shows the excerpt of every group its reader may read, the other group's too,"
              " and counts the private row as hidden", group,
              {"fact_id": f["m1"], "content": "考虑换工作", "evidence": groups, "evidence_hidden": 1})
    text = json.dumps(found, ensure_ascii=False)
    ctx.check("the reply carries no hidden evidence ID, author or text, nor a count or digest beyond evidence_hidden",
              all(x not in text for x in [HIDDEN_QUOTE, HIDDEN_TEXT, A, "readable_evidence", "proof"])
              and hidden_event not in [v for k, v in walk(found) if k in ("event_id", "event")])
    ctx.check("fact_id and query in one call are refused, and nothing is read",
              outcome.state(mixed) == "failed" and "evidence" not in mixed
              and "考虑换工作" not in json.dumps(mixed, ensure_ascii=False))
    trace = s.read("trace.read", {"kind": "turn", "identity": g["execution"], "content": True})
    tools = [i["payload"]["data"] for i in trace["items"] if i["kind"] == "tool" and isinstance(i.get("payload"), dict)]
    results = [t.get("result") for t in tools]
    whole = json.dumps(trace, ensure_ascii=False)
    ctx.check("the turn's trace keeps the tool results, and none holds a hidden evidence ID, author or text",
              "在读书会负责借书" in json.dumps(results, ensure_ascii=False)
              and all(x not in json.dumps(results, ensure_ascii=False) for x in [HIDDEN_QUOTE, A])
              and hidden_event not in [v for k, v in walk(trace) if k in ("event_id", "evidence")]
              and HIDDEN_QUOTE not in whole and HIDDEN_TEXT not in whole)
    ctx.check("the owner's logs, read after the turn completed, hold no hidden evidence ID, author or text",
              all(x not in logs for x in [HIDDEN_QUOTE, HIDDEN_TEXT, A, "event_id=%d" % hidden_event,
                                          '"event_id":%d' % hidden_event]))
    # Bea's merged account: her private chat shows her own profiles, never the old one stored under that account.
    b = s.turn("又是我。", None, B2)
    head = system(b["wire"])
    own = memory(s.tool(b, "read-own", "search_memory", {"fact_id": f["m1"]}))
    s.done(b)
    ctx.check("a merged account's private chat renders the root's profiles and never its own old one",
              "- [身份] 在准备考研（fact:%d）" % f["q1"] in head and "养了一只猫" not in head)
    ctx.equal("in the subject's own private chat another person's private row is still hidden",
              [own.get("evidence"), own.get("evidence_hidden")], [groups, 1])
    a = s.turn("我之前说过什么？", None, A)
    mine = memory(s.tool(a, "read-mine", "search_memory", {"fact_id": f["m1"]}))
    s.done(a)
    ctx.equal("in the writer's own private chat every row is shown, by event, with no hidden count",
              [mine.get("evidence"), "evidence_hidden" in mine],
              [groups + [{"event_id": hidden_event, "excerpt": HIDDEN_QUOTE}], False])
    return {"fact_id": f["m1"], "group": group, "subject_private": {"evidence": own.get("evidence"),
                                                                    "evidence_hidden": own.get("evidence_hidden")},
            "writer_private": {"evidence": mine.get("evidence")}, "exclusive_refusal": mixed,
            "trace_tool_results": len(results), "log_bytes_checked": len(logs.encode())}


def merged(ctx, s):
    """A merge never moves a profile to another owner, and never makes a source eligible where it was not."""
    f = s.facts
    old = s.read("memory.profile.show", {"person_id": B2, "audience": "private", "content": True})
    ctx.equal("the merged account's profile stays its own, marked merged and not rendered",
              [old["person_id"], old["merged_into"], old["version"], [e["text"] for e in old["entries"]]],
              [B2, B, 1, ["养了一只猫"]])
    ctx.check("a merged account's profile takes no new version",
              "merged_person" in s.refused("a merged account's profile takes no write", "memory.profile.apply",
                                           {"person_id": B2, "audience": "private", "expected_version": 1,
                                            "entries": [], "topics": [], "reason": "owner edit"}))
    ctx.check("after the merge the account's private-chat fact is still not public",
              "unavailable_fact" in s.refused("a merged private fact never enters the public profile",
                                              "memory.profile.apply",
                                              {"person_id": B, "audience": "public", "expected_version": 1,
                                               "entries": [entry(None, "养了一只猫", f["b2"])], "topics": [],
                                               "reason": "owner edit"}))
    ctx.equal("evidence keeps its original author through the merge",
              s.o.rows("SELECT e.author FROM memory_evidence e JOIN memory_facts x ON x.id=e.fact WHERE x.number=?", f["b2"]),
              [(B2,)])
    ctx.check("an owner is an ID, never a name", "unknown_person" in s.o.svc.command(
        "operator", "control", "read", "memory.profile.show", json.dumps({"person_id": "Bea", "audience": "public"}),
        accepted=False, name="a profile named by a person's name is refused"))
    with closing(sqlite3.connect(s.o.svc.data / "core.sqlite")) as db:
        refusals = []
        for statement in ["UPDATE memory_profiles SET audience='public' WHERE person='%s'" % B2,
                          "UPDATE memory_profile_versions SET audience='public' WHERE person='%s'" % B2,
                          "UPDATE memory_profiles SET person='%s' WHERE person='%s'" % (B, B2)]:
            try:
                db.execute(statement)
                db.commit()
                refusals.append(None)
            except sqlite3.DatabaseError as error:
                db.rollback()
                refusals.append(str(error))
    ctx.check("the store refuses to turn a private profile public or to move a profile to another person",
              all(r is not None and "profile_identity_immutable" in r for r in refusals))
    # Bix's private chat was another person's when Bix spoke of Bea there; merging Bix into Bea changes that for
    # neither her public profile nor a read in her private chat.
    public = [f[k] for k in ("p1", "p2", "p3", "p5", "p6", "p7")]
    available = s.read("memory.profile.show", {"person_id": B, "audience": "public"})["available"]
    ctx.equal("after the merge a fact with the merged account's earlier private evidence is still not public",
              available, {"facts": len(public), "signature": hashlib.sha256(",".join(map(str, public)).encode()).hexdigest()})
    b = s.turn("你记得我最近在忙什么吗？", None, B)
    read = memory(s.tool(b, "read-m3", "search_memory", {"fact_id": f["m3"]}))
    s.done(b)
    ctx.equal("her private chat shows the group excerpt and hides the merged account's earlier private one",
              [read.get("evidence"), read.get("evidence_hidden")],
              [[{"event_id": s.gB1["event"], "excerpt": "也喜欢爬山"}], 1])
    ctx.check("and no part of that private row", "Bea最近在学车" not in json.dumps(read, ensure_ascii=False)
              and s.pBix["event"] not in [v for k, v in walk(read) if k in ("event_id", "event")])
    return {"old_owner": B2, "root": B, "store_refusals": refusals, "public_after_merge": available,
            "private_read_after_merge": {"evidence": read.get("evidence"), "evidence_hidden": read.get("evidence_hidden")}}


def tool_reads(ctx, s):
    """A model's tool call reads profile content only as its conversation may see it: a group no private profile
    or private topic, a private chat only its counterpart's own. The operator, and a command, read all of it."""
    private = {"person_id": B, "audience": "private", "content": True}
    g = s.turn("帮我看看Bea的画像。", GROUP, A)  # Ann is a superuser
    handle, held = s.tool_call(g, "probe-group")
    in_group = {"show": s.rpc("control.read", "memory.profile.show", private, handle),
                "history": s.rpc("control.read", "memory.profile.history", private, handle),
                "diff": s.rpc("control.read", "memory.profile.diff",
                              {"person_id": B, "audience": "private", "from": 1, "to": 1}, handle)}
    public = s.rpc("control.read", "memory.profile.show", {"person_id": B, "audience": "public", "content": True},
                   handle)
    meta = s.rpc("control.read", "memory.profile.show", {"person_id": B, "audience": "private"}, handle)
    s.answer_tool(g, held)
    s.done(g)
    ctx.check("in a group a superuser's tool call reads no private profile content, history or diff",
              all("error" in r and "result" not in r and "在准备考研" not in json.dumps(r, ensure_ascii=False)
                  for r in in_group.values()))
    ctx.check("in a group the same tool call reads the public profile, and the private one's metadata",
              public.get("result", {}).get("entries", [{}])[0].get("text") == "读书会借书负责人"
              and meta.get("result", {}).get("version") == 1 and "entries" not in meta.get("result", {}))
    a = s.turn("看看我的画像。", None, A)
    handle, held = s.tool_call(a, "probe-private")
    other = s.rpc("control.read", "memory.profile.show", {"person_id": B, "audience": "public", "content": True},
                  handle)
    own = s.rpc("control.read", "memory.profile.show", {"person_id": A, "audience": "private", "content": True},
                handle)
    s.answer_tool(a, held)
    s.done(a)
    ctx.check("in a private chat the tool call reads only its counterpart's own profiles",
              "error" in other and "result" not in other and own.get("result", {}).get("entries") == [])
    full = s.read("memory.profile.show", private)
    ctx.equal("the operator still reads the private profile whole", [e["text"] for e in full["entries"]],
              ["在准备考研", "最近压力有点大"])
    return {"group_refused": sorted(in_group), "group_public": "result" in public,
            "private_other_refused": "error" in other, "private_own": "result" in own}


def versions(ctx, s):
    """Versions, topics in the same pass, Dream's checks, the owner's rollback, program cleanup, pinned lists."""
    f = s.facts
    run = s.mem("dream", "begin")
    s.write("memory.profile.unlock", {"person_id": C, "audience": "public"})
    shown = s.read("memory.profile.show", {"person_id": C, "audience": "public"})
    sig = shown["available"]["signature"]
    ctx.equal("the signature is SHA-256 of the available fact numbers, ascending, joined by commas",
              sig, hashlib.sha256(str(f["c1"]).encode()).hexdigest())
    good = {"entries": [entry("身份", "读书会场地负责人", f["c1"])], "topics": [topic("读书会场地预订负责", f["c1"])], "reason": "dream"}
    ctx.equal("a proposal without topics is refused whole: topics come in the same pass",
              "topics" in s.o.svc.command("operator", "memory", "dream", "stage", run["run"], json.dumps(
                  {"profiles": [{"person_id": C, "audience": "public", "base_version": 1, "signature": sig,
                                 "profile": {"entries": good["entries"], "reason": "dream"}}]}, ensure_ascii=False),
                  accepted=False, name="a Dream proposal without topics is refused"), True)

    def proposal(who, version, content, signature=sig):
        return {"person_id": who, "audience": "public", "base_version": version, "signature": signature,
                "profile": content}
    codes = s.stage(run["run"], [
        proposal(C, 1, dict(good, topics=[topic("甲", f["c1"]), topic("甲", f["c1"])])),
        proposal(C, 1, dict(good, topics=[topic(" ", f["c1"])])),
        proposal(C, 1, dict(good, topics=[topic("考研", f["q1"])])),
        proposal(B, 1, good, s.read("memory.profile.show", {"person_id": B, "audience": "public"})["available"]["signature"]),
        proposal(C, 1, good, "0" * 64)])["profiles"]
    ctx.equal("Dream's proposals are checked one by one: duplicate topics, empty topics, the same ACL for topics, the"
              " owner's lock, the signature",
              [c.get("code") for c in codes],
              ["duplicate_topic", "empty_topic", "unavailable_fact", "locked", "signature_changed"])
    written = s.stage(run["run"], [proposal(C, 1, good)])["profiles"][0]
    stale = s.stage(run["run"], [proposal(C, 1, good)])["profiles"][0]
    ctx.equal("a passing proposal writes entries and topics as one version; a stale base is refused",
              [written.get("version"), stale.get("code")], [2, "version_changed"])
    row = s.o.rows("SELECT source,run,entries,topics FROM memory_profile_versions WHERE person=? AND audience='public'"
                   " AND version=2", C)[0]
    ctx.equal("the Dream version names its run and holds its topics in the same row",
              [row[0], row[1], json.loads(row[2]), json.loads(row[3])],
              ["dream", run["run"], good["entries"], good["topics"]])
    pinned = s.write("memory.profile.pin", {"space": GROUP, "persons": [C, B]})
    ctx.equal("an owner pins a list", [pinned["members"], pinned["source"]], [[C, B], "owner"])
    ctx.equal("pinning does not change the published order until finish",
              [json.loads(r[0]) for r in s.o.rows("SELECT person_ids FROM memory_prompt_members WHERE space=?", GROUP)],
              [[B, C, D, E, F]])
    pending = s.turn("场地安排有变化吗？", None, C)
    ctx.equal("the prior profile is used in the actual request before publication",
              block(system(pending["wire"]), "[对方·公共画像]"), ["- [身份] 负责订场地（fact:%d）" % f["c1"]])
    s.done(pending)
    signed = s.o.rows("SELECT signature FROM memory_profiles WHERE person=? AND audience='public'", B)
    done = s.finish(run["run"])
    ctx.equal("publication clears both snapshots atomically", s.o.rows(
        "SELECT (SELECT count(*) FROM memory_profiles WHERE prompt_before_version IS NOT NULL),"
        "(SELECT count(*) FROM memory_prompt_members)"), [(0, 0)])
    published = s.turn("更新后再看场地安排。", None, C)
    ctx.check("a nine-character published topic reaches the next Main",
              good["topics"][0]["text"] in system(published["wire"]))
    s.done(published)
    ctx.equal("a pinned list survives Dream's finish though the window had messages",
              s.read("memory.profile.members", {"space": GROUP})["members"], [C, B])
    cleaned = s.read("memory.profile.history", {"person_id": B, "audience": "public", "content": True})["versions"]
    ctx.equal("Dream's finish writes a program version that drops the failed entry and topic, locked profile too",
              [(v["version"], v["source"]) for v in cleaned], [(1, "owner"), (2, "program")])
    ctx.check("the program version's reason names the failed fact", str(f["p4"]) in cleaned[-1]["reason"])
    cur = s.read("memory.profile.show", {"person_id": B, "audience": "public", "content": True})
    ctx.equal("the cleaned profile keeps its lock and its signature",
              [cur["locked"], s.o.rows("SELECT signature FROM memory_profiles WHERE person=? AND audience='public'", B),
               [e["text"] for e in cur["entries"]], [t["text"] for t in cur["topics"]]],
              [True, signed, ["读书会借书负责人", "做事先列清单", "和Cai是同事", "爱喝乌龙茶", "说话比较直", "周末常去户外"],
               ["读书会", "爬山"]])
    ctx.equal("a disabled person's profile is not cleaned while disabled",
              s.o.rows("SELECT version FROM memory_profiles WHERE person=? AND audience='public'", E), [(1,)])
    s.write("memory.profile.apply", {"person_id": B, "audience": "public", "expected_version": 2,
                                     "entries": [entry("身份", "读书会借书负责人", f["p1"])], "topics": [],
                                     "reason": "删去和Cai是同事、爱喝乌龙茶等条目"})
    back = s.write("memory.profile.rollback", {"person_id": B, "audience": "public", "expected_version": 3, "version": 1})
    ctx.equal("a rollback is a new owner version from version 1, rechecked and locked",
              [back["version"], back["locked"], back["dropped"]], [4, True, [f["p4"]]])
    diff = s.read("memory.profile.diff", {"person_id": B, "audience": "public", "from": 1, "to": 4})
    ctx.equal("the diff from 1 to 4 shows only the dropped entry and topic",
              [diff["added"], [e["text"] for e in diff["removed"]], diff["rewritten"], diff["unchanged"],
               [t["text"] for t in diff["topics"]["removed"]]],
              [[], ["喜欢爬山和拍鸟"], [], 6, ["拍鸟"]])
    listed = s.read("memory.profile.history", {"person_id": B, "audience": "public"})["versions"]
    ctx.equal("history keeps every version, oldest first, and holds no text without the content flag",
              [(v["version"], v["source"], "reason" in v) for v in listed],
              [(1, "owner", False), (2, "program", False), (3, "owner", False), (4, "owner", False)])
    return {"dream_run": run["run"], "proposal_codes": [c.get("code") for c in codes], "dream_version": written,
            "finish": {k: done.get(k) for k in ("status", "profiles")}, "history": listed, "rollback": back,
            "diff": {"removed": [e["text"] for e in diff["removed"]], "unchanged": diff["unchanged"]},
            "topics": {"published_chars": len(good["topics"][0]["text"]), "same_row": True}}


def signatures(ctx, s):
    """A void Dream call records only its attempt, never the signature: the profile stays due while its facts are
    the same, and is offered again at the next round its person speaks. An owner's apply carries the signature it
    read, and is refused once the available facts changed since."""
    t = s.turn("我最近在学做饭。", None, D)
    cooking = s.fact(t, D, "最近在学做饭")
    s.done(t)
    first = s.mem("dream", "begin")
    due = next((d for d in first["profiles"]["due"] if (d["person_id"], d["audience"]) == (D, "private")), None)
    ctx.check("a person's own private fact makes the private profile due", due is not None)
    voided = s.stage(first["run"], [{"person_id": D, "audience": "private", "base_version": due["version"],
                                     "signature": due["signature"], "profile": None}])["profiles"][0]
    s.finish(first["run"])
    stored = s.o.rows("SELECT signature,attempted_at IS NOT NULL FROM memory_profiles WHERE person=? AND"
                      " audience='private'", D)
    s.done(s.turn("今天天气不错。", None, D))
    second = s.mem("dream", "begin")
    again = next((d for d in second["profiles"]["due"] if (d["person_id"], d["audience"]) == (D, "private")), None)
    s.finish(second["run"])
    ctx.equal("a void call records its attempt and no signature, so the next round offers the same facts again",
              [voided.get("written"), stored, again and again["signature"]], [False, [(None, 1)], due["signature"]])
    read = s.read("memory.profile.show", {"person_id": D, "audience": "private"})
    t = s.turn("我也开始跑步了。", None, D)
    s.fact(t, D, "开始跑步")
    s.done(t)
    body = {"person_id": D, "audience": "private", "expected_version": read["version"],
            "entries": [entry("兴趣", "在学做饭", cooking)], "topics": [], "reason": "owner edit"}
    stale = s.attempt("control", "write", "memory.profile.apply", json.dumps(
        dict(body, request_id=s.request(), signature=read["available"]["signature"]), ensure_ascii=False))
    ctx.equal("an owner's apply against the facts it read is refused once they changed",
              [stale[0], "signature_changed" in str(stale[1])], [False, True])
    fresh = s.write("memory.profile.apply", body)
    ctx.equal("an apply after a fresh read goes through", fresh["version"], 1)

    def head():
        return s.o.rows("SELECT version,locked,signature FROM memory_profiles WHERE person=? AND audience='private'",
                        D)[0]

    def planned(text, version, **how):
        return s.write("memory.profile.apply", {**body, "expected_version": version,
                                                "entries": [entry("兴趣", text, cooking)], **how})
    recorded = head()[2]
    kept = planned("在学做家常菜", 1, keep_lock=True)
    ctx.equal("an unedited plan's apply leaves a locked profile locked", [kept["locked"], head()[:2]], [True, (2, 1)])
    s.write("memory.profile.unlock", {"person_id": D, "audience": "private"})
    t = s.turn("我还学了游泳。", None, D)
    s.fact(t, D, "学了游泳")
    s.done(t)
    partial = planned("在学做川菜", 2, keep_lock=True, incomplete=True)
    ctx.equal("an unfinished, unedited plan writes its version, takes no lock and records no signature",
              [partial["locked"], head()], [False, (3, 0, recorded)])
    whole = planned("在学做粤菜", 3, keep_lock=True)
    ctx.equal("the same apply of a finished plan records the signature it read",
              [whole["locked"], head()[:2], head()[2] != recorded], [False, (4, 0), True])
    ctx.equal("an edited plan's apply locks the profile", planned("在学做淮扬菜", 4)["locked"], True)
    return {"voided": voided, "offered_again": again is not None, "stale_apply": stale[1]}


def pins(ctx, s):
    """An owner's pin is checked whole before the old list goes: one to five persons, each active in that group."""
    tried = {}
    for name, persons in [("inactive_member", [C, Z]), ("no_members", []),
                          ("too_many_members", [B, C, D, E, F, H])]:
        tried[name] = s.attempt("control", "write", "memory.profile.pin",
                                json.dumps({"request_id": s.request(), "space": GROUP, "persons": persons}))
    ctx.equal("a pin naming a person who never spoke in the group, no one, or six persons is refused, each saying why",
              [(ok, code in str(r)) for code, (ok, r) in tried.items()], [(False, True)] * 3)
    listed = s.read("memory.profile.members", {"space": GROUP})
    ctx.equal("a refused pin leaves the pinned list whole", [listed["members"], listed["source"]], [[C, B], "owner"])
    return {code: r for code, (_, r) in tried.items()}


def chained(ctx, s):
    """K10 along a fact's successors: a version keeps the whole chain its IDs came by, so erasing any fact on it
    takes that text from every version; apply and rollback refuse a chain through an erased fact."""
    said = {}
    # k1 is said last: each later turn reads the earlier messages, and erasing a message also erases the facts
    # of every turn that read it, so only the last one's erasure leaves the rest of the chain standing.
    for key, text, body in [("r1", "我每天都喝咖啡。", "爱喝咖啡"), ("r2", "我早上要喝一杯咖啡。", "早上喝咖啡"),
                            ("r3", "咖啡是我每天的必需品。", "离不开咖啡"), ("k2", "新单位离家很近。", "新单位离家近"),
                            ("k1", "我换到城东的新单位了。", "在城东新单位上班")]:
        t = s.turn(text, GROUP, C)
        said[key] = (t, s.fact(t, C, body))
        s.done(t)
    n = {k: v[1] for k, v in said.items()}
    version = s.read("memory.profile.show", {"person_id": C, "audience": "public"})["version"]
    s.write("memory.profile.apply", {"person_id": C, "audience": "public", "expected_version": version,
                                     "entries": [entry("身份", "在城东新单位上班", n["k1"]), entry("兴趣", "爱喝咖啡", n["r1"])],
                                     "topics": [topic("新单位", n["k1"])], "reason": "owner edit"})

    def merge(source, target):
        """source merged into target, as the memory writer's merge leaves it."""
        s.stop()
        s.sql(("UPDATE memory_facts SET status='retracted' WHERE number=?", (n[source],)),
              ("INSERT INTO memory_equivalences(source,target,source_revision,target_revision,execution,operation)"
               " SELECT a.id,b.id,a.revision,b.revision,?,? FROM memory_facts a,memory_facts b WHERE a.number=?"
               " AND b.number=?", (said[target][0]["execution"], "fixture-" + source, n[source], n[target])))
        s.start()
    merge("k1", "k2")
    run = s.mem("dream", "begin")
    s.finish(run["run"])
    mapped = s.read("memory.profile.show", {"person_id": C, "audience": "public", "content": True})
    ctx.equal("Dream's cleanup maps a merged fact to its successor",
              [mapped["entries"][0]["fact_ids"], mapped["topics"][0]["fact_ids"]], [[n["k2"]], [n["k2"]]])
    merge("r1", "r2")
    merge("r2", "r3")
    s.op("privacy", "erase", "erase-k1", C, json.dumps([said["k1"][0]["event"]]))
    ctx.equal("erasing a message erases the fact it backs and no other on the chain",
              [s.o.rows("SELECT status FROM memory_facts WHERE number=?", n[k])[0][0]
               for k in ("k1", "k2", "r1", "r2", "r3")],
              ["erased", "active", "retracted", "retracted", "active"])
    rows = s.o.rows("SELECT version,entries,topics,reason FROM memory_profile_versions WHERE person=? AND"
                    " audience='public' ORDER BY version", C)
    ctx.check("an erased fact's text leaves every version, the one that cites its successor too",
              all("在城东新单位上班" not in e and "新单位" not in t for _, e, t, _ in rows))
    ctx.equal("each version whose content the erasure took loses its reason, and only those",
              [r == "（遗忘已清除）" for _, _, _, r in rows], [False, False, True, True])
    s.op("privacy", "erase", "erase-r2", C, json.dumps([said["r2"][0]["event"]]))
    back = s.write("memory.profile.rollback", {"person_id": C, "audience": "public", "expected_version": len(rows),
                                               "version": len(rows) - 1})
    ctx.equal("a rollback drops an entry whose chain passes through an erased fact",
              [back["dropped"], "爱喝咖啡" in str(s.read("memory.profile.show", {"person_id": C, "audience": "public",
                                                                              "content": True})["entries"])],
              [[n["r1"]], False])
    tried = [s.refused("an apply citing a fact merged through an erased one is refused", "memory.profile.apply",
                       {"person_id": C, "audience": "public", "expected_version": back["version"],
                        "entries": [entry("兴趣", "爱喝咖啡", n[k])], "topics": [], "reason": "owner edit"})
             for k in ("r1", "k1")]
    ctx.check("an apply citing a fact whose chain passes through an erased fact is refused",
              all("unavailable_fact" in r for r in tried))
    return {"facts": n, "versions": len(rows), "rollback": back}


def window(ctx, s):
    """Dream's member window: the previous finished run is the one before in run order, whatever its clock reads,
    and a previous run without an event mark starts the window at the messages observed since it began."""
    def dream():
        run = s.mem("dream", "begin")
        s.finish(run["run"])
        return run
    dream()
    s.done(s.turn("新群开张。", GROUP3, C))
    second = dream()
    ctx.equal("a group's first members are its speakers since the previous run",
              second["profiles"]["members"].get(GROUP3), [C])
    # The second run's clock reads far ahead, as after a clock step back on the next run.
    s.sql(("UPDATE memory_dream_runs SET started_at='2099-01-01T00:00:00Z' WHERE id=?", (second["run"],)))
    s.done(s.turn("我也来了。", GROUP3, D))
    third = dream()
    ctx.equal("the window starts at the previous run in run order, though its clock reads later",
              third["profiles"]["members"].get(GROUP3), [D])
    began = s.o.rows("SELECT CAST(strftime('%s',started_at) AS INTEGER)*1000 FROM memory_dream_runs WHERE id=?",
                     third["run"])[0][0]
    late = s.turn("我是之后才说话的。", GROUP3, F)
    s.done(late)
    early = s.turn("这条消息被记成更早。", GROUP3, H)
    s.done(early)
    # The third run as one finished before migration 0074 added the mark, so it has none; Hal's message,
    # admitted after Fay's, was observed before that run began.
    s.sql(("UPDATE memory_dream_runs SET events=NULL WHERE id=?", (third["run"],)),
          ("UPDATE events SET observed_at=? WHERE id=?", (began + 60000, late["event"])),
          ("UPDATE events SET observed_at=? WHERE id=?", (began - 60000, early["event"])))
    fourth = dream()
    ctx.equal("after a run without a mark the window counts the messages observed since it began",
              fourth["profiles"]["members"].get(GROUP3), [F])
    return {"members": [r["profiles"]["members"].get(GROUP3) for r in (second, third, fourth)]}


def resumed(ctx, s):
    """A fact read paired before reads were projected and replayed after the upgrade: the model reads it again
    through the projection, so neither the proof nor another chat's row comes back."""
    f = s.facts
    cfg = s.o.svc.data / "yuki.toml"
    configured = cfg.read_text(encoding="utf-8")
    s.stop()
    # Main is off while the message is recorded, so the owner that pays for its turn is the one killed below.
    cfg.write_text(configured[:configured.rindex("\n[main]\n")], encoding="utf-8")
    s.start()
    event = s.send("Bea之前是不是说过换工作的事？", GROUP, A)
    s.stop()
    cfg.write_text(configured, encoding="utf-8")
    with ThreadPoolExecutor(max_workers=1) as pool:
        death = pool.submit(kill_writer, ctx, s.o.svc.data, "compact_crash_child",
                            "paired-before-normal-observation", {}, sample="v69")
        _, q = s.o.wire(s.model)
        reply(q, calls=[call("resume-read", "search_memory", {"fact_id": f["m1"]})])
        death.result()
    execution = s.o.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
    paired = s.o.rows("SELECT paired_receipt FROM model_tool_intents WHERE execution=? AND call_id='resume-read'",
                      execution)
    ctx.check("the read was paired before the owner died", len(paired) == 1 and paired[0][0] is not None)
    # The receipt as a reader paired it before the projection: one flat row with the read's proof and every
    # readable row.
    now = memory(json.loads(paired[0][0]))
    old = {"fact_id": now["fact_id"], "revision": 1, "status": now["status"], "body": now["content"]}
    old["proof"] = "fixture-proof"
    old["readable_evidence"] = [{"kind": "event", "event": s.gB1["event"], "author": B, "quote": "在读书会负责借书"},
                                {"kind": "event", "event": s.pA["event"], "author": A, "quote": HIDDEN_QUOTE}]
    s.sql(("UPDATE model_tool_intents SET paired_receipt=? WHERE execution=? AND call_id='resume-read'",
           (json.dumps(old, ensure_ascii=False), execution)))
    s.start()
    wire, q = s.o.wire(s.model)
    s.requests += 2
    shown = json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == "resume-read"))
    reply(q, "NO_REPLY")
    s.o.finished(event)
    text = json.dumps(shown, ensure_ascii=False)
    ctx.check("the replayed read holds neither the proof nor the readable rows, nor anything of the private row",
              all(x not in text for x in ["readable_evidence", "proof", HIDDEN_QUOTE, A])
              and s.pA["event"] not in [v for k, v in walk(shown) if k in ("event_id", "event")])
    groups = [{"event_id": s.gB1["event"], "excerpt": "在读书会负责借书"},
              {"event_id": s.g2B["event"], "excerpt": "考虑换个工作环境"}]
    ctx.equal("it reads as the projection shows it in the group",
              [shown.get("body"), shown.get("evidence"), shown.get("evidence_hidden")], ["考虑换工作", groups, 1])
    return {"replayed": shown}


def shapes(ctx, s):
    """A version's nested shape is checked as it is written. An older malformed row fails only where it is read:
    a group still shows the public profiles, an erasure still runs, and no failure prints the row's value."""
    f = s.facts
    VERSION = "INSERT INTO memory_profile_versions(person,audience,version,entries,topics,source,reason,created_at)" \
              " VALUES(?,?,?,?,?,'owner','fixture','2026-12-01T00:00:00Z')"
    malformed = [('["fixture"]', "[]"),
                 (json.dumps([{"section": None, "text": "fixture", "fact_ids": []}]), "[]"),
                 (json.dumps([{"section": None, "text": "fixture", "fact_ids": ["%d" % f["q1"]]}]), "[]"),
                 (json.dumps([{"section": None, "text": "fixture", "fact_ids": [f["q1"]], "extra": 1}]), "[]"),
                 ("[]", json.dumps([{"fact_ids": [f["q1"]]}]))]
    refused = []
    with closing(sqlite3.connect(s.o.svc.data / "core.sqlite")) as db:
        for n, (entries, topics) in enumerate(malformed):
            try:
                db.execute(VERSION, (B, "private", 90 + n, entries, topics))
                refused.append(None)
            except sqlite3.DatabaseError as e:
                refused.append(str(e))
        db.rollback()
    ctx.check("the store refuses a version whose entry or topic is not an object with text and integer fact IDs",
              all(r is not None and "profile_shape_invalid" in r for r in refused))
    kept = s.o.rows("SELECT entries FROM memory_profile_versions WHERE person=? AND audience='private' AND version=1",
                    B)[0][0]
    s.sql(("UPDATE memory_profile_versions SET entries='[\"fixture\"]' WHERE person=? AND audience='private'"
           " AND version=1", (B,)))
    mark = len(s.log.read_bytes())
    g = s.turn("最近大家都在忙什么？", GROUP, D)
    shown = block(system(g["wire"]), "[群成员画像]") or []
    s.done(g)
    ctx.check("a malformed private version leaves the group's public profiles shown",
              "- [身份] 读书会借书负责人（fact:%d）" % f["p1"] in shown)
    b = s.turn("在吗？", None, B)
    head = system(b["wire"])
    s.done(b)
    logs = s.log.read_bytes()[mark:].decode("utf-8", "replace")
    ctx.check("the chat that reads it logs a fixed code, never the row's value or a decoder's message",
              "memory_profile_render_failed: profile_snapshot_invalid" in logs
              and all(x not in logs for x in ["fixture", "invalid type", "struct Entry"]) and "fixture" not in head)
    read = s.o.svc.command("operator", "control", "read", "memory.profile.history",
                           json.dumps({"person_id": B, "audience": "private", "content": True}), accepted=False,
                           name="a malformed version is refused by code")
    ctx.check("the owner's read of it is refused by a fixed code, without the value",
              "profile_snapshot_invalid" in read and "fixture" not in read and "invalid type" not in read)
    t = s.turn("我周末去钓鱼。", GROUP, F)
    x = s.fact(t, F, "周末去钓鱼")
    s.done(t)
    ok, erased = s.attempt("privacy", "erase", "erase-shape", F, json.dumps([t["event"]]))
    ctx.equal("an erasure runs past a malformed older version",
              [ok, s.o.rows("SELECT status FROM memory_facts WHERE number=?", x)], [True, [("erased",)]])
    # An older snapshot with an entry that rests on no fact, beside the malformed one: neither is shown, and
    # Dream's cleanup reports each by person and audience under a fixed code while the rest of its round finishes.
    version = s.o.rows("SELECT version FROM memory_profiles WHERE person=? AND audience='public'", C)[0][0]
    held = s.o.rows("SELECT entries FROM memory_profile_versions WHERE person=? AND audience='public' AND version=?",
                    C, version)[0][0]
    s.sql(("UPDATE memory_profile_versions SET entries=? WHERE person=? AND audience='public' AND version=?",
           (json.dumps(json.loads(held) + [{"section": None, "text": "无据之言", "fact_ids": []}], ensure_ascii=False),
            C, version)))
    mark = len(s.log.read_bytes())
    c = s.turn("在吗？", None, C)
    head = system(c["wire"])
    s.done(c)
    run = s.mem("dream", "begin")
    finished, done = s.attempt("memory", "dream", "finish", run["run"], json.dumps({"status": "completed"}))
    logs = s.log.read_bytes()[mark:].decode("utf-8", "replace")
    ctx.write("malformed-snapshots.json", {"shown": "无据之言" in head, "finished": finished, "finish": done})
    ctx.check("an entry that rests on no fact is never shown", "无据之言" not in head)
    cleaned = done.get("profiles", {}).get("cleaned", []) if finished else []
    ctx.check("Dream's finish reports each malformed snapshot by person and audience under a fixed code, and its"
              " round finishes",
              finished and done.get("status") == "completed"
              and {(r["person_id"], r["audience"]): r["code"] for r in cleaned if "code" in r}
              == {(B, "private"): "profile_snapshot_invalid", (C, "public"): "profile_snapshot_invalid"}
              and all(x not in json.dumps(done, ensure_ascii=False) + logs for x in ["fixture", "无据之言", "invalid type"]))
    s.sql(("UPDATE memory_profile_versions SET entries=? WHERE person=? AND audience='private' AND version=1",
           (kept, B)),
          ("UPDATE memory_profile_versions SET entries=? WHERE person=? AND audience='public' AND version=?",
           (held, C, version)))
    return {"refused": refused, "log": "memory_profile_render_failed: profile_snapshot_invalid", "erasure": ok}


def receipts(ctx, s):
    """A profile write's refusal is its request's receipt: the same request ID replays the refusal after the
    profile reached the version it named, and only a new ID writes."""
    f = s.facts
    stale = s.apply_body(H, "public", 2, [entry("兴趣", "会弹吉他也爱唱歌", f["h1"])], [])
    first = s.attempt("control", "write", "memory.profile.apply", json.dumps(stale, ensure_ascii=False))
    s.write("memory.profile.apply", {k: v for k, v in s.apply_body(H, "public", 1, [entry("身份", "会弹吉他的人", f["h1"])],
                                                                   []).items() if k != "request_id"})
    again = s.attempt("control", "write", "memory.profile.apply", json.dumps(stale, ensure_ascii=False))
    ctx.equal("a write against a version the profile is not at is a version conflict, and the same request ID"
              " replays that refusal once the profile reached the version",
              [(ok, "version_conflict" in str(r)) for ok, r in (first, again)], [(False, True), (False, True)])
    ctx.equal("the replay wrote nothing",
              s.o.rows("SELECT version FROM memory_profiles WHERE person=? AND audience='public'", H), [(2,)])
    ok, receipt = s.attempt("control", "read", "operation.get", json.dumps({"request_id": stale["request_id"]}))
    ctx.equal("the request's receipt keeps the failure",
              [ok, receipt.get("status") if ok else receipt, receipt.get("error_category") if ok else None],
              [True, "failed", "version_conflict"])
    ok, retried = s.attempt("control", "write", "memory.profile.apply",
                            json.dumps(dict(stale, request_id=s.request()), ensure_ascii=False))
    ctx.equal("the same write under a new request ID is the next version", [ok, retried.get("version") if ok else retried],
              [True, 3])
    return {"refused": first[1], "replayed": again[1], "receipt": receipt, "retried": retried}


def erased(ctx, s):
    """K10: an erased fact leaves every version that cited it, and the reason of every version that cited it or
    removed it, since a reason may quote what it removed; a forgotten person's profiles go whole."""
    f = s.facts
    # Two more owner versions: the first removes the facts about to be erased and quotes one in its reason, the
    # second neither cites nor removes them.
    s.write("memory.profile.apply", {"person_id": B, "audience": "public", "expected_version": 4,
                                     "entries": [entry("身份", "读书会借书负责人", f["p1"]),
                                                 entry("做事方式", "做事先列清单", f["p3"])],
                                     "topics": [], "reason": "去掉和Cai是同事那几条"})
    s.write("memory.profile.apply", {"person_id": B, "audience": "public", "expected_version": 5,
                                     "entries": [entry("身份", "读书会借书负责人", f["p1"])], "topics": [],
                                     "reason": "只留身份"})
    s.op("privacy", "erase", "erase-gb3", B, json.dumps([s.gB3["event"]]))
    gone = [f["p5"], f["p6"], f["p7"]]
    rows = s.o.rows("SELECT version,entries,topics,reason FROM memory_profile_versions WHERE person=? AND"
                    " audience='public' ORDER BY version", B)
    cited = [n for _, e, t, _ in rows for x in json.loads(e) + json.loads(t) for n in x["fact_ids"]]
    ctx.check("no version cites an erased fact, and none keeps its text in its entries, topics or reason",
              not set(cited) & set(gone)
              and not any(x in e + t + r for _, e, t, r in rows for x in ["和Cai是同事", "爱喝乌龙茶", "说话比较直"]))
    ctx.equal("every version that cited an erased fact, or removed one from the version before, loses its reason,"
              " and only those", [r == "（遗忘已清除）" for _, _, _, r in rows], [True, True, True, True, True, False])
    s.op("privacy", "forget", "forget-hal", H)
    ctx.equal("a forgotten person's profiles and versions go whole",
              s.o.rows("SELECT (SELECT count(*) FROM memory_profiles WHERE person=?1),"
                       "(SELECT count(*) FROM memory_profile_versions WHERE person=?1)", H), [(0, 0)])
    return {"erased_facts": gone, "versions_after": len(rows), "forgotten": H}


def partial_topics(ctx, s):
    """Replay the selector responses through the writer. No external model is invoked."""
    t = s.turn("我每周都会组织读书分享会。", GROUP, Z)
    fact = s.fact(t, Z, "每周组织读书分享会")
    s.done(t)
    run = s.mem("dream", "begin")["run"]
    ident = {"person_id": Z, "audience": "public"}
    signature = s.read("memory.profile.show", ident)["available"]["signature"]
    row = {"section": "兴趣", "text": "组织读书分享会", "facts": ["f_1"]}
    label = {"text": "每周读书分享会安排", "facts": ["f_1"]}
    valid = {"entries": [row], "topics": [label]}

    def stage(version, *responses):
        proposal = dict(ident, base_version=version, signature=signature, responses=list(responses))
        return s.stage(run, [proposal])["profiles"][0]

    def state():
        return s.o.rows("SELECT version,signature,attempted_at IS NOT NULL FROM memory_profiles "
                        "WHERE person=? AND audience='public'", Z)

    issues = {"unknown": [dict(label, facts=["f_99"])], "reference": [dict(label, facts=["ref_1"])],
              "duplicate": [label, label], "blank": [dict(label, text=" ")]}
    for i, (name, labels) in enumerate(issues.items()):
        result = stage(0 if i == 0 else 1, dict(valid, topics=labels))
        ctx.equal(name + " leaves the verified portion pending", [result.get("version"), result.get("code"),
                  result.get("responses_received"), state()], [1, None, 1, [(1, None, 1)]])
        view = s.read("memory.profile.show", dict(ident, content=True))
        ctx.equal(name + " never records a bad topic", [view["entries"], view["topics"]],
                  [[entry("兴趣", row["text"], fact)], []])
    malformed = dict(valid, entries=[{"text": "缺少事实"}])
    failed = stage(1, malformed, malformed)
    ctx.equal("both malformed replies count, with no replacement", [failed["code"], failed["responses_received"],
              state()], ["schema_validation", 2, [(1, None, 1)]])
    repaired = stage(1, malformed, valid)
    ctx.equal("the repaired nine-character topic publishes once", [repaired["responses_received"], state()],
              [2, [(2, signature, 1)]])
    rejected = stage(2, valid, malformed)
    ctx.equal("a valid first reply never authorizes a second", [rejected["code"], state()],
              ["unexpected_repair", [(2, signature, 1)]])
    ctx.equal("unchanged content needs no new version", stage(2, valid)["written"], False)
    ctx.equal("a later partial update cannot erase a published topic", stage(2, dict(valid, topics=issues["unknown"]))["written"], False)
    after = s.read("memory.profile.show", dict(ident, content=True))
    ctx.equal("the topic still cites the original fact", after["topics"], [topic(label["text"], fact)])
    s.finish(run)
    return {"fixtures": list(issues), "failed": failed, "repaired": repaired, "source": fact}


def source_review(ctx):
    """The domain review: every pinned migration the card maps is the oracle's own blob."""
    review = json.loads((ctx.root / REVIEW).read_text(encoding="utf-8"))
    oracle = json.loads((ctx.root / "baseline/v4/delta-oracles/migration-semantic-map.json").read_text(encoding="utf-8"))
    pinned = {m["version"]: m["blob_sha"] for m in oracle["migrations"]}
    for item in review["migrations"]:
        raw = (ctx.root / "baseline/v4/delta-oracles/migrations" / item["file"]).read_bytes()
        blob = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
        ctx.equal("the reviewed %s is the pinned oracle blob" % item["file"], [blob, item["blob_sha"]],
                  [pinned[item["version"]], pinned[item["version"]]])
    ctx.equal("the review is read at the oracle's pin", review["pin"], oracle["a1"])
    ctx.check("every review item is verified or pending with its reason",
              all(i["status"] == "verified" or (i["status"] == "pending" and i.get("reason"))
                  for i in review["migrations"] + review["pulls"] + review["contracts"] + [review["conversion"]]))
    current = json.loads((ctx.root / "tests/fixtures/CORE-069/main-sources.json").read_bytes())
    ctx.equal("the profile review uses the current functional baseline", current["commit"],
              "704dd0bb48d25cd2997aa7cb1deb61aa456221d8")
    chain = json.loads((ctx.root / "baseline/v4/upstream-0181.lock.json").read_bytes())["chain"]
    for revision in ("0164", "0166", "0181"):
        item = chain[revision]
        ctx.equal("the main migration agrees with the retained oracle " + revision,
                  current["files"][item["path"]], item["blob"])
    return {**current, "historical_review": review}
