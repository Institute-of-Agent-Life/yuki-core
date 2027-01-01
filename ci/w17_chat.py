"""W17 E63. python3 -B ci/w17_chat.py --preparation --out artifacts/ci/w17-chat-01

Keep policy decisions separate from real ingress, durable effects and delivery.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4
import zipfile

OUT = Path("/tmp/yuki/out")

def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def emit(path, value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2).encode()
    path.write_bytes(data)
    return sha(data)


def inventory(public):
    commands = public["chat"]
    aliases = public["alias_targets"]
    check(len(commands) == 253 and len(aliases) == 26 and set(public["chat_aliases"]) == aliases.keys()
          and set(aliases.values()) <= commands.keys(), "wrong chat inventory")
    return commands, aliases


def launch():
    import w17_pack
    import win_docker as win
    from v4.intake_main import BOOK, verify_book

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--core", type=Path, default=win.ROOT.parent / "core-main-final186")
    p.add_argument("--desk", type=Path, default=win.ROOT.parent / "desk-main-044-locked")
    p.add_argument("--ext", type=Path, default=win.ROOT.parent / "ext-main-046-check")
    p.add_argument("--preparation", action="store_true")

    args = p.parse_args()
    verify_book(BOOK)
    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        source = w17_pack.pack(args.core.resolve(), args.ext.resolve(), stream, args.preparation)
        candidate = dict(CORE=source["host_commit"], EXT=source["extension"]["commit"],
                         DESK=w17_pack.git(args.desk, "rev-parse", "HEAD^{commit}").decode().strip())
        name = "audit/public-coverage.json"
        raw = (BOOK / name).read_bytes()
        check(raw == w17_pack.git(args.core, "show", candidate["CORE"] + ":docs/taskbook/main/" + name),
              "unmatched chat contract")
        inventory(json.loads(raw))
        with zipfile.ZipFile(stream, "a", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("w17_chat.py", Path(__file__).read_bytes())
            archive.writestr("public-coverage.json", raw)
            peer = w17_pack.git(args.core, "show", candidate["CORE"] + ":tests/peers/onebot/peer.py")
            archive.writestr("peer.py", peer)
            archive.writestr("chat-source.json", json.dumps(dict(candidate=candidate, upstream=w17_pack.YUKI,
                peer_sha256=sha(peer), inventory_sha256=sha(raw), driver_sha256=sha(Path(__file__).read_bytes()))))
        digest = sha(stream.getvalue())
        extract = ("import hashlib,io,sys,zipfile; data=sys.stdin.buffer.read(); "
                   "hashlib.sha256(data).hexdigest()==sys.argv[1] or sys.exit('transfer digest mismatch'); "
                   "zipfile.ZipFile(io.BytesIO(data)).extractall()")
        command = ("set -eu\nmkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out\ncd /tmp/yuki/work\n"
                   f"python3 -B -c {shlex.quote(extract)} {digest}\nexec python3 -B w17_chat.py --guest {digest}")
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        return win.run(image, args.out.resolve(), stream, history, command=command, stage_name="W17:E63")




def key():
    return str(uuid4())


def authorize(binary, name, target, spec, guard):
    """Exercise the actual Rust preflight using the trusted adapter's input shape."""
    checks = []
    context = dict(command=name, actor="owner", target="owner", entry="private", work="unit", revision=1,
                   generation=1, operator=True, private=True, original=9, payload_hash=sha(b"{}"))
    if target.startswith("/ai admin config "):
        context.update(config="context.compact_trigger_tokens", scope="global")
        if target.endswith(" set"):
            context["value"] = 4096

    def ask(**change):
        guard()
        cmd = dict(context, **change)
        reply = subprocess.run([binary, "authority"], input=json.dumps(cmd).encode(),
                               env={"PATH": os.defpath}, capture_output=True, timeout=10)
        check(reply.returncode in (0, 1), "authority subprocess")
        row = dict(case=change, exit=reply.returncode)
        if reply.returncode:
            check(not reply.stdout and len(reply.stderr) < 160, "unexpected authority diagnostic")
            row["error"] = reply.stderr.decode().strip()
        else:
            result = json.loads(reply.stdout)
            check(result["command"] == target and len(bytes.fromhex(result["binding"])) == 32,
                  "wrong canonical command")
            row["decision"] = result
        checks.append(row)
        return row

    allowed = ask()
    gaps = []
    if allowed["exit"]:
        gaps.append("manager rejected the supplied path")
    else:
        decision = allowed["decision"]
        for field, claim in [("changes", "changes"), ("irreversible", "confirmation")]:
            if field in spec and decision[claim] != spec[field]:
                gaps.append("policy mismatch: " + field)
        if ask()["decision"] != decision or ask(revision=2)["decision"]["binding"] == decision["binding"]:
            gaps.append("binding not deterministic or not versioned")
        if name != target:
            if ask(command=target).get("decision") != decision:
                gaps.append("alias binding differs from target")
        member = ask(operator=False)
        if spec.get("who") == "superuser" and not member["exit"]:
            gaps.append("operator check missing")
        if spec.get("who") in ("self", "everyone") and member["exit"]:
            gaps.append("ordinary user rejected")
        if not ask(operator=False, target="other")["exit"]:
            gaps.append("foreign target accepted")
        if not ask(private=False)["exit"] and spec.get("private"):
            gaps.append("private-only restriction missing")
        if not ask(original=None)["exit"] and any(spec.get(k) for k in
                                                ("changes", "irreversible", "message_only", "requires_message")):
            gaps.append("original message not required")
        if not ask(generation=0)["exit"]:
            gaps.append("invalid generation accepted")
    return dict(canonical=target, checks=checks, gaps=gaps)


class Trial:
    def __init__(self, root, guard):
        self.root = root
        self.guard = guard
        self.failures = {}
        self.actions = {}
        self.nodes = {}  # upstream nodeid -> the scene that answers it and what that saw; ci/upstream_nodes.py reads them
        self.running = None

    def observe(self, name, layer, **observed):
        self.actions.setdefault(name, []).append(dict(layer=layer, **observed))

    def witness(self, node, **seen):
        """The last word of a scene that shows what this upstream test shows."""
        check(node not in self.nodes, "a test witnessed twice")
        self.nodes[node] = dict(scene=self.running, **seen)

    @contextmanager
    def run(self, name):
        self.guard()
        before, outer, self.running = set(self.actions), self.running, name
        try:
            yield
        except Exception as exc:
            tb = exc.__traceback__
            while tb.tb_next and tb.tb_next.tb_frame.f_code is not check.__code__:
                tb = tb.tb_next
            self.failures[name] = dict(type=type(exc).__name__, source=Path(tb.tb_frame.f_code.co_filename).name,
                                       line=tb.tb_lineno)
            if isinstance(exc, ReplyFailure):
                self.failures[name]["reply"] = exc.diagnostic
            for path in self.actions.keys() - before:
                del self.actions[path]
        finally:
            self.running = outer
        self.guard()


class ReplyFailure(AssertionError):
    """Only fixed phase names and counters may enter the report, never arguments or reply text."""

    def __init__(self, phase, mid, event, parts, skipped, cause):
        super().__init__(phase)
        self.diagnostic = dict(phase=phase, message=mid, event=event, parts=parts, skipped=skipped,
                               cause=type(cause).__name__)


class Scene:
    def __init__(self, directory):
        from assembled_backend import Candidate
        directory.mkdir()
        self.host = host = Candidate(directory)
        # Match the unpaced command harness. One synthetic user exercises many
        # independent commands within a minute, including across restarts.
        host.env.update(PER_USER_REQUESTS_PER_MINUTE="1000000", PER_GROUP_REQUESTS_PER_MINUTE="1000000",
                        DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS="0", DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS="0")
        self.actor, self.other = key(), key()
        with host.running():
            self.users = []
            for actor, native in ((self.actor, "200"), (self.other, "201")):
                host.op("person", "create", actor)
                opened = host.op("account", "open", "qq", "compact", native, "1", "--person", actor, "--start", "1")
                self.users.append(opened["account"])
            self.bot = host.op("account", "open", "qq", "compact", "100", "1", "--start", "1")["assignment"]

    def rows(self, sql, *args):
        with closing(sqlite3.connect((self.host.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def send(self, text, *, other=False, source=None, extra=(), group=None):
        frame = dict(source=source or key(), account=self.users[int(other)], bot_stage=self.bot,
                     observed=200, occurred=200, kind="message", sender={"nickname": "Alice"}, reply_bot="100",
                     segments=[dict(type="text", text=text), *extra])
        if group:
            frame["space"] = group
        return self.host.op("ingress", "record", json.dumps(frame), "--accept")

    def answer(self, event):
        """The reply the command stored. Management commands run after admission, so it is waited for."""
        from backend_lifecycle import wait
        def reply():
            check(not self.rows("SELECT 1 FROM limited_inputs WHERE event=?", event), "command rate limited")
            return self.rows("""SELECT o.payload FROM memory_command_events c JOIN operations o
                               ON o.namespace=c.execution AND o.operation_id='memory-reply:'||c.event
                               WHERE c.event=? AND o.target='send'""", event)
        result, = wait(reply, "missing command answer")
        return json.loads(result[0])["text"]


def memory(trial, scene, admin):
    prefix = "/ai admin memory" if admin else "/ai memory"
    with scene.host.running():
        def submit(action, args="", **kw):
            text = " ".join(part for part in [prefix, action, args] if part)
            event = scene.send(text, **kw)["event"]
            return event, scene.answer(event)

        # Yuki 4.2.1 lets everyone manage their own memory under either prefix (commands/admin.py `_memory`).
        check(scene.rows("SELECT admin FROM persons WHERE id=?", scene.actor) == [(0,)], "actor is an administrator")
        source = key()
        event, answer = submit("add", "fixture tea", source=source)
        added = json.loads(answer)
        fact = added["fact"]
        check(added["outcome"] == "active" and added["revision"] == 1, "add receipt")
        check(submit("add", "fixture tea", source=source) == (event, answer), "duplicate add")
        check(scene.rows("SELECT count(*) FROM memory_facts") == [(1,)], "duplicate fact")
        trial.observe(prefix + " add", "Rust ingress", event=event, revision=1, duplicate_effects=0)
        expected = json.loads(submit("list")[1])["items"]
        check(len(expected) == 1 and expected[0]["fact"] == fact and expected[0]["body"] == "fixture tea",
              "incorrect memory list")
        check(json.loads(submit("")[1])["items"] == expected, "default list mismatch")
        trial.observe(prefix + " list", "Rust ingress", facts=1, matched_shorthand=True)
        trial.observe(prefix, "Rust ingress", facts=1, matched_explicit=True)
        check(json.loads(submit("show", fact)[1])["items"] == expected, "show mismatch")
        evidence = json.loads(submit("evidence", fact)[1])["items"][0]
        check(evidence["fact"] == fact and evidence["evidence"] and evidence["readable_evidence"] == 1,
              "missing source")
        check("無法使用" in submit("show", fact, other=True)[1], "foreign read disclosed a private fact")
        for action, body in (("correct", " stolen"), ("invalidate", ""), ("delete", "")):
            check("無法使用" in submit(action, fact + body, other=True)[1], "foreign write accepted")
        check(scene.rows("SELECT revision,status FROM memory_facts WHERE id=?", fact) == [(1, "active")],
              "foreign write changed a private fact")
        check("fixture tea" not in submit("show", fact, group="700")[1], "private fact shown in a group")
        trial.observe(prefix + " show", "Rust ingress", foreign_read_refused=True, group_read_refused=True)
        trial.observe(prefix + " evidence", "Rust ingress", visible_sources=1)
        for revision, (command, body, status) in enumerate((
            ("correct", "fixture coffee", "active"), ("update", "fixture water", "active"),
            ("invalidate", "", "retracted"), ("restore", "", "active"), ("delete", "", "retracted")), 2):
            event, value = submit(command, (fact + " " + body).strip())
            receipt = json.loads(value)
            check(receipt == dict(fact=fact, revision=revision, outcome=status), "wrong edit")
            stored, = scene.rows("""SELECT f.status,v.body FROM memory_facts f JOIN memory_versions v
                                    ON v.fact=f.id AND v.revision=f.revision WHERE f.id=? AND f.revision=?""",
                                 fact, revision)
            check(stored[0] == status and (not body or stored[1] == body), "edit not persisted")
            trial.observe(prefix + " " + command, "Rust ingress", event=event, revision=revision, state=status)


def forget(trial, scene):
    with scene.host.running():
        scene.send("/ai forgetme 确认 1")
        check(not scene.rows("SELECT * FROM own_erasure_previews"), "inline confirmation accepted")
        preview = scene.send("/ai forgetme", source="preview")
        n = preview["event"]
        check(preview["forgetme"] == {"number": n, "state": "preview"}
              and f"确认 {n}" in scene.answer(n), "wrong preview")
        check(scene.send("/ai forgetme", source="preview")["event"] == n, "preview replay")
        scene.send(f"确认 {n+1}")
        scene.send(f"确认 {n}", other=True)
        scene.send(f"确认 {n} extra")
        scene.send("", extra=[dict(type="reply", native_id="missing", snapshot=dict(text=f"确认 {n}"))])
        check(not scene.rows("SELECT * FROM forgotten_people"), "unexpected erasure")
        receipt = scene.send(f"确认 {n}。")
        check(receipt["forgetme"] == {"state": "revoked"}, "erasure missing")
        check(scene.rows("SELECT enabled FROM persons WHERE id=?", scene.actor) == [(0,)]
              and scene.rows("SELECT enabled FROM persons WHERE id=?", scene.other) == [(1,)], "wrong owner")
        trial.observe("/ai forgetme", "Rust ingress", preview=n, confirmed=receipt["event"],
                      rejected=["inline", "wrong number", "other actor", "extra text", "quote"], revoked=True)


def controls(trial, scene):
    from backend_personal_checks import scripted
    from backend_lifecycle import wait

    scene.host.env["PLUGIN_SYSTEM_ENABLED"] = "true"  # scripted() waits for its connector to connect.
    with scripted(scene.host) as (driver, marker, _):
        def control(command):
            event = scene.send(command)["event"]
            sql = "SELECT command,generation FROM main_controls WHERE event=?"
            wait(lambda: scene.rows(sql, event), "control not committed")
            row, = scene.rows(sql, event)
            check(row[0] == command, "wrong control")
            return row[1], scene.answer(event)

        before, helped = control("/ai help")
        check("/ai compact" in helped and "/ai admin help" in helped, "wrong help")
        check(scene.answer(scene.send("/ai")["event"]) == helped, "alias differs from help")
        trial.observe("/ai help", "Rust ingress", generation_after=before, answered=True)
        trial.observe("/ai", "Rust ingress", matched_explicit=True)

        def finished(text):
            event = scene.send(text)["event"]
            wait(lambda: scene.rows("SELECT 1 FROM executions WHERE source=? AND state='completed'", event),
                 "fixture turn not finished")

        finished("the first fixture turn")
        finished("the second fixture turn")
        manual = scene.send("/ai compact private focus")["event"]
        check(scene.answer(manual) == "已压缩当前会话的公共上下文。", "compaction not answered as published")
        check(scene.rows("SELECT focus FROM compact_manual WHERE event=?", manual) == [("private focus",)],
              "wrong manual request")
        check(scene.rows("""SELECT t.diagnostic,x.state FROM main_turns t JOIN executions x ON x.id=t.execution
                            WHERE x.source=?""", manual) == [("published", "completed")], "compaction incomplete")
        check(scene.rows("SELECT count(*) FROM compact_jobs WHERE state='published'") == [(1,)], "missing checkpoint")
        trial.observe("/ai compact", "Rust ingress", event=manual, focus_bound=True, checkpoints=1)
        again = scene.send("/ai admin session compact")["event"]
        check("压缩" in scene.answer(again), "session compact not answered")
        check(scene.rows("SELECT count(*) FROM compact_manual") == [(2,)], "session compact not dispatched")
        trial.observe("/ai admin session compact", "Rust ingress", event=again)

        for text in ("/ai new", "/ai compact"):
            event = scene.send(text, group="700")["event"]
            check(scene.answer(event) == "权限不足：群聊新会话和公共历史压缩仅限超级管理员。", "group session unprotected")
            check(not scene.rows("SELECT 1 FROM main_controls WHERE event=?", event), "group window reset")
        for name in ("/ai new", "/ai admin session new"):
            old, _ = control("/ai help")
            event = scene.send(name)["event"]
            check("新的历史窗口" in scene.answer(event), "window reset not answered")
            check(scene.rows("SELECT command,generation FROM main_controls WHERE event=?", event)
                  == [("/ai new", old + 1)], "wrong window transition")
            trial.observe(name, "Rust ingress", generation_before=old, generation_after=old + 1,
                          group_member_refused=True)

        for n, name in enumerate(("/ai stop", "/ai admin session stop")):
            check(scene.answer(scene.send(name)["event"]) == "当前没有正在处理的 AI 请求。", "stopped nothing")
            turn = scene.send(f"{marker} held turn {n}")["event"]
            driver.next()
            check("没有" in scene.answer(scene.send(name, other=True)["event"]), "another person stopped the turn")
            check(scene.answer(scene.send(name)["event"]) == "已取消当前 AI 请求。", "turn not stopped")
            check(scene.rows("SELECT cancelled,state FROM executions WHERE source=?", turn) == [(1, "held")],
                  "turn still runs")
            driver.release()
            trial.observe(name, "Rust ingress", turn=turn, foreign_stop_refused=True)


class Chat:
    """Private messages through a OneBot loopback: each answer is read from the wire and confirmed."""
    LAYER = "Rust OneBot loopback"

    def __init__(self, trial, scene, peer):
        self.trial, self.scene, self.peer = trial, scene, peer
        self.number = 8000
        self.event = None

    def post(self, text, user, mid):
        self.peer.send(dict(self_id=100, post_type="message", message_type="private", user_id=user, message_id=mid,
                            time=1700000000 + mid, sender={"nickname": "Alice"},
                            message=[dict(type="text", data={"text": text})]))

    def ask(self, text, user=200):
        from backend_lifecycle import wait
        self.number += 1
        mid = self.number
        self.event = None
        received, skipped = [], 0
        phase = "post"
        try:
            self.post(text, user, mid)
            phase = "admission"
            event, = wait(lambda: self.scene.rows("""SELECT l.event_id FROM event_locators l
                         JOIN events e ON e.id=l.event_id WHERE l.native_id=? AND l.receiver=?
                         AND json_extract(e.envelope,'$.kind')='message'""", str(mid), self.scene.bot),
                         "message not admitted")
            self.event = event[0]
            phase = "command"
            expected = self.scene.answer(self.event)
            phase = "delivery"
            for index in range(64):
                # A timeout inside socket.makefile().read would poison this peer for every later case.
                check(not self.peer.idle(5), "no OneBot frame")
                frame = self.peer.receive()
                check(frame is not None, "OneBot unavailable")
                sending = frame["action"].startswith("send_")
                data = {"message_id": 100000 + mid * 64 + index} if sending else {}
                # Offline fixture commands and notifications can be queued for this very recipient.
                # Acknowledge them too, but count only children of the current event's send.
                plan = self.scene.rows("""SELECT p.ordinal, count(*) OVER (), 'social:'||p.child
                    FROM memory_command_events c JOIN social_parts p ON p.namespace=c.execution
                    AND p.operation_id='memory-reply:'||c.event WHERE c.event=? ORDER BY p.ordinal""", self.event)
                self.peer.send(dict(echo=frame["echo"], status="ok", retcode=0, data=data))
                if not any(echo == frame["echo"] for _, _, echo in plan):
                    skipped += 1
                    continue
                phase = "recipient"
                check(frame["action"] == "send_private_msg" and str(frame["params"].get("user_id")) == str(user),
                      "command sent to wrong destination")
                phase = "sequence"
                ordinal, total, echo = plan[len(received)]
                check(ordinal == len(received) and echo == frame["echo"], "command part out of order")
                message = frame["params"]["message"]
                part = "".join(s["data"]["text"] for s in message if s["type"] == "text") \
                    if isinstance(message, list) else message
                received.append(part)
                if len(received) == total:
                    break
                phase = "delivery"
            else:
                raise AssertionError("missing command reply")
            phase = "content"
            self.verify_parts(expected, received)
            phase = "confirmation"
            wait(lambda: self.scene.rows("SELECT 1 FROM memory_command_events WHERE event=? AND reply_state='confirmed'",
                                         self.event), "reply not confirmed")
            return expected
        except Exception as exc:
            raise ReplyFailure(phase, mid, self.event, len(received), skipped, exc) from exc

    @staticmethod
    def verify_parts(expected, received):
        # social::content::outbound_text and social::split::sections, with the default QQ limits.
        import re
        text = expected.rsplit("<yuki-state>", 1)[0].replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
        text = "\n".join(line.rstrip() for line in text.split("\n")).strip()
        structured = re.search(r"(?m)^[ \t]*(?:`{3}|~~~|[-*+]\s+|\d+[.)、]\s+|>\s+|#{1,6}\s+|\|.*\|[ \t]*$)", text)
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        sections = [text]
        if not structured and len(lines) > 1:
            groups = [[] for _ in range(min(10, len(lines)))]
            for i, line in enumerate(lines):
                groups[i * len(groups) // len(lines)].append(line)
            sections = ["\n".join(group) for group in groups]
        if all(len(section) <= 1800 for section in sections):
            check(received == sections, "wrong command reply sections")
        else:
            # Long sections can split again at punctuation or the transport limit.
            check(all(0 < len(part) <= 1800 for part in received) and
                  "".join(received) == "".join(sections), "wrong long command reply")

    def data(self, text, user=200):
        answer = self.ask(text, user)
        check(answer[:1] in "{[", "expected a structured answer: " + text.split("/ai ")[1][:24])
        return json.loads(answer)

    def proved(self, *names, **detail):
        for name in names:
            self.trial.observe(name, self.LAYER, event=self.event, delivered=True, **detail)

    def confirm(self, text, user=200):
        """The two steps of an irreversible command, with the refusals between them."""
        asked = self.ask(text, user)
        number = self.event
        check(asked.endswith(f"请单独回复“确认 {number}”后执行。"), "irreversible command did not ask")
        check(self.scene.rows("SELECT state FROM chat_commands WHERE event=?", number) == [("asked",)], "not waiting")
        stranger = 201 if user == 200 else 200
        check(self.ask(f"确认 {number}", stranger) == "没有等你确认的这一项。", "another person confirmed")
        check(self.scene.rows("SELECT state FROM chat_commands WHERE event=?", number) == [("asked",)], "consumed")
        return number


FIXTURE = "[fixture] "


def management(trial, scene):
    """Every family the Host answers from its own store, on one Host."""
    from peer import Peer
    from backend_lifecycle import wait

    host, actor, other = scene.host, scene.actor, scene.other
    host.env["CLI_CHAT_QQ"] = key()
    with host.running():
        first = scene.send("/ai ping")["event"]
        scene.answer(first)
        cited = json.loads(scene.answer(scene.send("/ai memory add fixture roof garden")["event"]))["fact"]
        computer = host.pair(actor, "connector")["device_id"]
        execution, entry = scene.rows("""SELECT x.id,e.entry_id FROM executions x JOIN events e ON e.id=x.source
                                         WHERE e.id=?""", first)[0]
    # Fixture rows, written while the Host is stopped. The model tool and the connector that normally write
    # them have their own cases; these commands only read and change what is there.
    folder = host.work / "webui-config"
    folder.mkdir(exist_ok=True)
    secret = folder / "command.secrets.json"
    secret.write_text(json.dumps({actor: {"FIXTURE_KEY": {"value": "fixture-canary"}}}))
    secret.chmod(0o600)
    soul = host.data / "SOUL.md"
    if not soul.exists():
        soul.write_text("fixture original soul\n")
    tasks = {}
    with closing(sqlite3.connect(host.data / "core.sqlite")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        for name, status in (("own", "active"), ("admin", "active"), ("ended", "completed")):
            row = db.execute("INSERT INTO schedules(owner,creator_execution,entry,status,next_due) VALUES(?,?,?,?,?)",
                             (actor, execution, entry, status, None if status == "completed" else 4102444800000))
            tasks[name] = row.lastrowid
            db.execute("INSERT INTO schedule_versions VALUES(?,1,?,?,?,'UTC')",
                       (row.lastrowid, FIXTURE + name, FIXTURE + name, '{"type":"after","seconds":7200}'))
        db.execute("""INSERT INTO schedule_occurrences(schedule,version,planned_utc,execution,owner,entry,status,profile)
                      VALUES(?,1,1700000000000,?,?,?,'succeeded','{}')""", (tasks["own"], execution, actor, entry))
        # Two versions of the person's private profile, as a Dream run would leave them: one empty, one line.
        number, = db.execute("SELECT number FROM memory_facts WHERE id=?", (cited,)).fetchone()
        stamp = "2026-01-01T00:00:00Z"
        db.execute("""INSERT INTO memory_profiles(person,audience,version,created_at,updated_at)
                      VALUES(?,'private',2,?,?)
                      ON CONFLICT(person,audience) DO UPDATE SET version=2""", (actor, stamp, stamp))
        for version, entries in ((1, []), (2, [dict(text="fixture roof garden", fact_ids=[number])])):
            db.execute("INSERT INTO memory_profile_versions VALUES(?,'private',?,?,'[]','program',?,NULL,?)",
                       (actor, version, json.dumps(entries), FIXTURE + "profile", stamp))
        instance = key()
        db.execute("INSERT INTO agent_instances(id,device,local_id,catalog,epoch) VALUES(?,?,'fixture',?,1)",
                   (instance, computer, json.dumps(dict(label="fixture agent", driver="codex"))))
        db.commit()
    host.config.write_text(host.base + f"""
[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="CLI_CHAT_QQ"
""")
    admin = "/ai admin "

    with host.running(), closing(Peer(f"127.0.0.1:{host.port}", "100", host.env["CLI_CHAT_QQ"])) as peer:
        wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
        chat = Chat(trial, scene, peer)

        def person(field, who):
            return scene.rows(f"SELECT {field} FROM persons WHERE id=?", who)[0][0]

        with trial.run("member"):
            check(chat.ask("/ai ping").startswith("pong ("), "wrong ping")
            chat.proved("/ai ping")
            check("数据库：正常" in chat.ask("/ai status"), "wrong status")
            chat.proved("/ai status")
            check(chat.ask(admin + "status").startswith("Yuki "), "wrong admin status")
            chat.proved(admin + "status")
            check("chat_commands：运行中" in chat.ask(admin + "status features"), "missing worker")
            chat.proved(admin + "status features")
            who = chat.ask("/ai whoami")
            check(actor in who and "账号：200" in who and other not in who, "wrong person")
            chat.proved("/ai whoami")
            directory = chat.ask(admin + "help")
            check("memory：" in directory and "person：" in directory, "wrong directory")
            chat.proved(admin + "help")
            check(chat.ask("/ai admin") == directory, "alias differs")
            chat.proved("/ai admin")
            check("person merge" in chat.ask(admin + "search 合并"), "search missed a command")
            chat.proved(admin + "search")
            # An unknown first word is ordinary chat. It has no command reply to await.
            unknown = scene.send("/ai nonsense")["event"]
            check(scene.rows("SELECT ask FROM message_readings WHERE event=?", unknown) == [("chat",)]
                  and not scene.rows("SELECT 1 FROM memory_command_events WHERE event=?", unknown),
                  "unknown command entered management")
            people = scene.rows("SELECT count(*) FROM persons")
            for text in ("person create stolen", f"person grant {actor}", "character name stolen",
                         "presence list", "binding attach x qq 1"):
                check("只限超级管理员" in chat.ask(admin + text), "member ran an administrator's command")
            check(scene.rows("SELECT count(*) FROM persons") == people and not person("admin", actor),
                  "refused command had an effect")
            check("forbidden" in chat.ask(admin + "person show " + other), "another person's profile disclosed")
            check("只限超级管理员" in chat.ask(admin + "binding list all"), "every binding disclosed")

        with trial.run("link"):
            answer = chat.ask("/ai link")
            code = answer.split("绑定码：")[1].split("（")[0]
            paired = host.http("/client/v1/pair", body=dict(code=code, device_label="fixture client"))
            check(scene.rows("SELECT original_person FROM device_origins WHERE device_id=?", paired["device_id"])
                  == [(actor,)], "code paired another person")
            chat.proved("/ai link", paired=True)
            listed = chat.data(admin + "device list")["items"]
            check({d["id"] for d in listed} == {computer, paired["device_id"]}, "wrong devices")
            check(paired["token"] not in json.dumps(listed), "device token disclosed")
            chat.proved(admin + "device list", admin + "device")

        with trial.run("own memory"):
            fact = json.loads(chat.ask("/ai memory add fixture green tea"))["fact"]
            number, = scene.rows("SELECT number FROM memory_facts WHERE id=?", fact)[0]
            for prefix in ("/ai ", admin):
                items = chat.data(prefix + f"memory list before {number + 1}")["items"]
                check({i["fact"] for i in items} == {fact, cited}, "wrong filtered list")
                check(chat.data(prefix + f"memory history {number}")["versions"][0]["body"] == "fixture green tea",
                      "wrong versions")
                chat.proved(prefix + "memory history")
                check(chat.data(prefix + f"memory explain {number}")["memory"]["fact"] == fact, "wrong explanation")
                chat.proved(prefix + "memory explain")
                check(chat.data(prefix + "memory conflicts") == {"items": []}, "invented conflict")
                chat.proved(prefix + "memory conflicts", conflicts=0)
                check("not_found" in chat.ask(prefix + f"memory history {number}", 201), "foreign fact disclosed")
            check("forbidden" in chat.ask(admin + "memory list all"), "every memory disclosed")
            chat.data(admin + "memory index status")
            chat.proved(admin + "memory index status")
            check(chat.data(admin + "memory doctor")["healthy"] is True, "unhealthy fixture memory")
            chat.proved(admin + "memory doctor")
            check(chat.data(admin + "memory embedding status")["mode"] == "lexical-only", "wrong index mode")
            chat.proved(admin + "memory embedding status")

        with trial.run("own layers"):
            for prefix in ("/ai ", admin):
                chat.data(prefix + "memory resident status")
                chat.proved(prefix + "memory resident status", read_only=True)
                check(chat.data(prefix + "memory episodes status")["row"] is None, "invented episode")
                chat.proved(prefix + "memory episodes status", episodes=0)

        with trial.run("own profile"):
            sql = "SELECT locked FROM memory_profiles WHERE person=? AND audience='private'"
            for prefix in ("/ai ", admin):
                changed = chat.data(prefix + "memory profile diff private 1 2")
                check(len(changed["added"]) == 1 and not changed["removed"], "wrong profile difference")
                chat.proved(prefix + "memory profile diff")
            # Version 2 cites an explicit /ai memory add. Private profiles recheck citations
            # on rollback, so restoring it drops the fact and leaves the empty version unchanged.
            cited_number, = scene.rows("SELECT number FROM memory_facts WHERE id=?", cited)[0]
            for prefix, target, written, dropped in (("/ai ", 1, True, []), (admin, 2, False, [cited_number])):
                reply = chat.data(prefix + f"memory profile rollback private {target}")
                result = reply["result"]
                check(reply["change"]["to"] == target and result["person_id"] == actor
                      and result["written"] is written and result["dropped"] == dropped
                      and result["version"] == 3 and result["locked"] is True, "wrong rollback receipt")
                row, = scene.rows("""SELECT p.version,json_array_length(v.entries),p.locked FROM memory_profiles p
                    JOIN memory_profile_versions v USING(person,audience,version)
                    WHERE p.person=? AND p.audience='private'""", actor)
                check(row == (3, 0, 1), "profile not rolled back")
                chat.proved(prefix + "memory profile rollback", version=3, written=written, dropped=len(dropped))
            for prefix in ("/ai ", admin):
                check(chat.data(prefix + "memory profile show private")["person_id"] == actor, "wrong profile")
                chat.proved(prefix + "memory profile show")
                chat.data(prefix + "memory profile history private")
                chat.proved(prefix + "memory profile history")
                chat.data(prefix + "memory profile lock private")
                check(scene.rows(sql, actor) == [(1,)], "profile not locked")
                chat.proved(prefix + "memory profile lock")
                chat.data(prefix + "memory profile unlock private")
                check(scene.rows(sql, actor) == [(0,)], "profile not unlocked")
                chat.proved(prefix + "memory profile unlock")
            check("只限超级管理员" in chat.ask(f"/ai memory profile lock user {other} private"), "foreign profile locked")
            check(scene.rows(sql, other) in ([], [(0,)]), "refused lock had an effect")

        with trial.run("automation"):
            for prefix, task in (("/ai automation ", tasks["own"]), (admin + "automation ", tasks["admin"])):
                base = prefix.strip()
                shown = chat.ask(base)
                check(f"[ID {task}]" in shown and FIXTURE + "ended" not in shown, "wrong current tasks")
                chat.proved(base)
                check(chat.ask(prefix + "list") == shown, "list differs")
                chat.proved(prefix + "list")
                ended = chat.ask(prefix + "completed")
                check(f"[ID {tasks['ended']}]" in ended, "wrong ended tasks")
                chat.proved(prefix + "completed")
                check(chat.data(prefix + f"show {task}")["id"] == task, "wrong task")
                chat.proved(prefix + "show")
                for name in ("show", "history", "pause", "cancel", "run"):
                    check("not_found" in chat.ask(prefix + f"{name} {task}", 201), "foreign task reached")
                state = "SELECT status FROM schedules WHERE id=?"
                for name, reply, now in (("pause", "任务已暂停。", "paused"), ("resume", "任务已恢复。", "active"),
                                         ("run", "任务已进入待执行队列。", "active"),
                                         ("cancel", "任务已取消。", "cancelled")):
                    check(chat.ask(prefix + f"{name} {task}") == reply, "wrong task answer")
                    check(scene.rows(state, task) == [(now,)], "task state unchanged")
                    chat.proved(prefix + name, state=now, foreign_refused=True)
            check(chat.ask("/ai automation archive") == chat.ask("/ai automation completed"), "archive differs")
            chat.proved("/ai automation archive")
            runs = chat.data(f"/ai automation history {tasks['own']}")["runs"]
            check([r["status"] for r in runs] == ["succeeded"], "wrong run history")
            chat.proved("/ai automation history")
            chat.data(admin + f"automation history {tasks['own']}")
            chat.proved(admin + "automation history")

        with trial.run("sharing"):
            check(chat.data(admin + "computer list")["computers"][0]["id"] == computer, "wrong computers")
            chat.proved(admin + "computer list", admin + "computer")
            check(chat.data(admin + "agent")["own"][0]["instance_id"] == instance, "wrong agents")
            chat.proved(admin + "agent")
            check(chat.data(admin + "share list")["instances"][0]["instance_id"] == instance, "wrong shares")
            chat.proved(admin + "share list", admin + "share")
            check(not chat.data(admin + "share list", 201)["instances"], "foreign instance disclosed")
            host.op("person", "set-admin", other, "true")
            check("not_found" in chat.ask(admin + f"computer grant {computer} {actor} stolen", 201), "foreign grant")
            check("not_found" in chat.ask(admin + f"share grant {instance} {actor} stolen", 201), "foreign share")
            host.op("person", "set-admin", other, "false")
            check(not scene.rows("SELECT 1 FROM personal_computer_grants UNION SELECT 1 FROM agent_shares"), "stolen")

        host.op("person", "set-admin", actor, "true")

        with trial.run("grants"):
            grant = chat.data(admin + f"computer grant {computer} {other} fixture files")["id"]
            check(scene.rows("SELECT grantee,revoked FROM personal_computer_grants WHERE id=?", grant)
                  == [(other, None)], "computer not granted")
            chat.proved(admin + "computer grant")
            chat.data(admin + "computer revoke " + grant)
            check(scene.rows("SELECT revoked IS NOT NULL FROM personal_computer_grants WHERE id=?", grant) == [(1,)],
                  "computer grant kept")
            chat.proved(admin + "computer revoke")
            share = chat.data(admin + f"share grant {instance} {other} fixture agent")["id"]
            check(scene.rows("SELECT grantee,revoked FROM agent_shares WHERE id=?", share) == [(other, None)],
                  "agent not shared")
            chat.proved(admin + "share grant")
            chat.data(admin + "share revoke " + share)
            check(scene.rows("SELECT revoked IS NOT NULL FROM agent_shares WHERE id=?", share) == [(1,)], "share kept")
            chat.proved(admin + "share revoke")
            check(chat.data(admin + "device revoke " + computer)["revoked"] is True, "device not revoked")
            check(scene.rows("SELECT revoked IS NOT NULL FROM personal_devices WHERE id=?", computer) == [(1,)],
                  "device still active")
            chat.proved(admin + "device revoke")

        with trial.run("memory management"):
            fact, = scene.rows("SELECT id FROM memory_facts WHERE person=? ORDER BY number DESC", actor)[0]
            found = chat.data(admin + f"memory search person {actor} green")["items"]
            check([i["fact"] for i in found] == [fact], "wrong memory search")
            check(not chat.data(admin + f"memory search person {other} green")["items"], "search left its person")
            chat.proved(admin + "memory search")
            given = chat.data(admin + f"memory add user {other} fixture blue bicycle")["fact"]
            check(scene.rows("SELECT person,status FROM memory_facts WHERE id=?", given) == [(other, "active")],
                  "memory not written for that person")
            facts = scene.rows("SELECT count(*) FROM memory_facts")
            refused = chat.ask(admin + f"memory add user {actor} stolen", 201)
            check(refused == "此操作無法使用，請核對原 ID、參數及目前權限。"
                  and scene.rows("SELECT count(*) FROM memory_facts") == facts, "member wrote another person's memory")
            chat.proved(admin + "memory add", for_person=True)
            check("operation_unavailable" in chat.ask(admin + "memory embedding doctor"), "checked a missing connection")
            check(chat.data(admin + "memory dream list")["run_count"] == 0, "invented Dream run")
            chat.proved(admin + "memory dream list", runs=0)
            check(chat.data(admin + "memory self-reflection status")["name"] == "memory_self_reflection", "wrong row")
            chat.proved(admin + "memory self-reflection status")

        with trial.run("route"):
            stage, = scene.rows("SELECT id FROM assignments WHERE original_person=? AND kind='person'", actor)[0]
            check(chat.data(admin + "route set " + stage)["binding_id"] == stage, "route not set")
            check(scene.rows("SELECT entry,enabled FROM proactive_routes WHERE person=?", actor) == [(entry, 1)],
                  "wrong route")
            chat.proved(admin + "route set")
            check(chat.data(admin + "route show")["binding_id"] == stage, "wrong route answer")
            chat.proved(admin + "route show")

        with trial.run("person"):
            made = chat.data(admin + "person create fixture one")
            one = made["result"].get("resource_id") or made["result"]["id"]
            check(person("name", one) == "fixture one", "person not created")
            chat.proved(admin + "person create")
            count = scene.rows("SELECT count(*) FROM persons")
            chat.post(admin + "person create fixture one", 200, chat.number)
            check(chat.ask("/ai ping").startswith("pong"), "redelivery blocked the conversation")
            check(scene.rows("SELECT count(*) FROM persons") == count, "redelivery created a second person")
            check(one in [p["id"] for p in chat.data(admin + "person list")["items"]], "person not listed")
            chat.proved(admin + "person list", admin + "person")
            check(chat.data(admin + "person show " + one)["id"] == one, "wrong person")
            chat.proved(admin + "person show")
            for text, field, value in (("rename {} fixture two", "name", "fixture two"), ("disable {}", "enabled", 0),
                                       ("enable {}", "enabled", 1)):
                chat.data(admin + "person " + text.format(one))
                check(person(field, one) == value, "person unchanged")
                chat.proved(admin + "person " + text.split()[0])
            # What is confirmed is what was shown: a change in between is shown again and asked again.
            number = chat.confirm(admin + "person grant " + one)
            chat.data(admin + f"person rename {one} fixture renamed")
            again = chat.ask(f"确认 {number}")
            check("version_conflict" in again and "fixture renamed" in again and person("admin", one) == 0
                  and again.endswith(f"请单独回复“确认 {chat.event}”后执行。"), "a changed person was granted")
            check(chat.ask(f"确认 {chat.event}").startswith("已执行 person grant。") and person("admin", one) == 1,
                  "the second preview could not be confirmed")
            chat.data(admin + "person revoke " + one)
            # An undo stands against what its own change left, not against what is there now.
            chat.data(admin + "person disable " + one)
            change, = scene.rows("SELECT max(id) FROM chat_changes")[0]
            chat.data(admin + f"person rename {one} fixture two")
            check("version_conflict" in chat.ask(f"/ai admin undo {change}") and person("enabled", one) == 0,
                  "an undo passed over a later change")
            chat.data(admin + "person enable " + one)
            for text, after in ((f"grant {one}", lambda: person("admin", one) == 1),
                                (f"revoke {one}", lambda: person("admin", one) == 0)):
                if text.startswith("grant"):
                    number = chat.confirm(admin + "person " + text)
                    check(person("admin", one) == 0, "granted before confirmation")
                    check(chat.ask(f"确认 {number}").startswith("已执行 person grant。"), "grant not confirmed")
                    chat.proved("/ai confirm", confirmed=number)
                else:
                    chat.data(admin + "person " + text)
                check(after(), "administration unchanged")
                chat.proved(admin + "person " + text.split()[0])
            two = chat.data(admin + "person create fixture three")["result"]
            two = two.get("resource_id") or two["id"]
            number = chat.confirm(admin + f"person merge {two} {one}")
            check(chat.ask(f"确认 {number}").startswith("已执行 person merge。"), "merge not confirmed")
            check(person("current_root", two) == one, "not merged")
            chat.proved(admin + "person merge", confirmed=number)
            number = chat.confirm(admin + "person forget " + one)
            check(chat.ask(f"确认 {number}").startswith("已执行 person forget。"), "forget not confirmed")
            check(scene.rows("SELECT 1 FROM forgotten_people WHERE person=?", one), "not forgotten")
            chat.proved(admin + "person forget", confirmed=number)

        with trial.run("binding"):
            def bound(field, binding):
                return scene.rows(f"SELECT {field} FROM assignments WHERE id=?", binding)[0][0]
            made = chat.data(admin + f"binding attach {other} qq 900 fixture account")["result"]["resource_id"]
            check(bound("original_person", made) == other, "wrong binding owner")
            chat.proved(admin + "binding attach")
            check(chat.data(admin + f"binding attach {other} qq 900 fixture account")["result"]["resource_id"] == made,
                  "a second binding of one account")
            check("不能解除已有绑定" in chat.ask("/ai admin undo") and bound("status", made) == "active",
                  "an undo took a binding it had not made")
            check(made in json.dumps(chat.data(admin + "binding list " + other)), "binding not listed")
            chat.proved(admin + "binding list", admin + "binding")
            check(chat.data(admin + "binding show " + made)["external_account_id"] == "900", "wrong binding")
            chat.proved(admin + "binding show")
            for name in ("disable", "enable"):
                chat.data(admin + f"binding {name} {made}")
                check((bound("status", made) == "active") == (name == "enable"), "binding state unchanged")
                chat.proved(admin + "binding " + name)
            number = chat.confirm(admin + f"binding transfer {made} {actor}")
            check(chat.ask(f"确认 {number}").startswith("已执行 binding transfer。"), "transfer not confirmed")
            moved, = scene.rows("""SELECT a.id FROM assignments a JOIN accounts c ON c.id=a.account_id
                                   WHERE c.native='900' AND a.original_person=? AND a.status='active'""", actor)[0]
            chat.proved(admin + "binding transfer", confirmed=number)
            chat.data(admin + "binding unbind " + moved)
            check(bound("status", moved) == "ended", "binding kept")
            chat.proved(admin + "binding unbind")

        with trial.run("presence"):
            def current(native):
                return scene.rows("""SELECT a.id,a.kind FROM assignments a JOIN accounts c ON c.id=a.account_id
                                     WHERE c.native=? AND a.status!='ended'""", native)
            made = chat.data(admin + "presence register qq 901")["result"]["resource_id"]
            check(current("901") == [(made, "self")], "presence not registered")
            chat.proved(admin + "presence register")
            check(made in json.dumps(chat.data(admin + "presence list")), "presence not listed")
            chat.proved(admin + "presence list", admin + "presence")
            check(chat.data(admin + "presence show " + made)["external_account_id"] == "901", "wrong presence")
            chat.proved(admin + "presence show")
            for name, field, value in (("disable", "enabled", False), ("enable", "enabled", True),
                                       ("ingest-disable", "ingest_eligible", False),
                                       ("ingest-enable", "ingest_eligible", True)):
                chat.data(admin + f"presence {name} {made}")
                check(chat.data(admin + "presence show " + made)[field] is value, "presence unchanged")
                chat.proved(admin + "presence " + name)
            number = chat.confirm(admin + f"presence transfer {made} {other}")
            check(chat.ask(f"确认 {number}").startswith("已执行 presence transfer。"), "transfer not confirmed")
            check(current("901")[0][1] == "person", "presence not transferred")
            chat.proved(admin + "presence transfer", confirmed=number)
            made = chat.data(admin + "presence register qq 902")["result"]["resource_id"]
            chat.data(admin + "presence unregister " + made)
            check(not current("902"), "presence kept")
            chat.proved(admin + "presence unregister")

        with trial.run("character"):
            for name, text, field in (("name", "fixture Yuki", "display_name"), ("bio", "fixture bio", "bio")):
                chat.data(admin + f"character {name} {text}")
                check(chat.data(admin + "character show")[field] == text, "character unchanged")
                chat.proved(admin + "character show", admin + "character " + name)
            chat.data(admin + "character soul set fixture soul\nsecond line")
            chat.proved(admin + "character soul set")
            check("fixture soul\nsecond line" in chat.ask(admin + "character soul"), "soul not saved")
            chat.proved(admin + "character soul")

        with trial.run("platform"):
            # The health list only includes registered bots and installed gateways, plus QQ.
            host.op("account", "open", "qq_official", "102000001", "100", "1", "--start", "1")
            before = chat.data(admin + "platform list")["platforms"]
            check(before["qq"]["connected"] is True and before["qq_official"]["connected"] is False
                  and all("settings" not in row for row in before.values()), "wrong platforms")
            chat.proved(admin + "platform list", admin + "platform")
            # Credentials are saved by the desktop, never from chat.
            found = host.op("control", "read", "platform.list", "{}")
            host.op("control", "write", "platform.apply", json.dumps(dict(request_id=key(), platform="qq_official",
                expected_revision=found["revision"], enabled=False, settings=dict(app_id="fixture-old"),
                secrets=dict(app_secret="fixture-canary"))))
            chat.data(admin + "platform set qq_official app_id fixture-app")
            check(chat.data(admin + "platform show qq_official")["settings"]["app_id"] == "fixture-app", "not saved")
            chat.proved(admin + "platform set", admin + "platform show")
            for name in ("enable", "disable"):
                check("只限超级管理员" in chat.ask(admin + f"platform {name} qq_official", 201), "member changed a platform")
                chat.data(admin + f"platform {name} qq_official")
                check(chat.data(admin + "platform show qq_official")["enabled"] is (name == "enable"), "platform unchanged")
                chat.proved(admin + "platform " + name)

        with trial.run("records"):
            check("person." in chat.ask(admin + "changes"), "missing change records")
            chat.proved(admin + "changes")
            request = chat.ask(admin + "changes person").split(" · ")[0]
            check(request in json.dumps(chat.data(admin + "operation " + request)), "wrong operation")
            chat.proved(admin + "operation <id>")
            chat.data(admin + "operation show " + request)
            chat.proved(admin + "operation show")
            newest = chat.event
            check(f"{newest} · " in chat.ask(admin + "trace list"), "wrong turn list")
            chat.proved(admin + "trace list")
            check(f"编号 {first} · completed" in chat.ask(admin + f"trace {first}"), "wrong trace")
            chat.proved(admin + "trace")
            chat.data(admin + "usage all")
            chat.proved(admin + "usage")
            names = chat.ask(admin + "secret list")
            check(names == "FIXTURE_KEY  最近使用 未使用", "wrong secret names")
            chat.proved(admin + "secret list", admin + "secret")

        stored = "".join(r[0] for r in scene.rows("SELECT payload FROM operations WHERE operation_id LIKE 'memory-reply:%'"))
        check("fixture-canary" not in stored and host.env["CLI_CHAT_QQ"] not in stored, "secret in an answer")


SKILL = """---
name: w17-weekly
description: when a weekly summary is due
allowed-tools: shell
---
# Weekly
Read the fixture calendar.
"""


@contextmanager
def public_file():
    """One SKILL.md on loopback, an origin the configuration names."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    site = dict(text=SKILL, asked=[])

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            site["asked"].append(self.path)
            raw = site["text"].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        site["origin"] = f"http://127.0.0.1:{server.server_port}"
        try:
            yield site
        finally:
            server.shutdown()
            thread.join()


def knowledge(trial, scene):
    """A person's preferences, command secrets and skills, from typed messages."""
    from peer import Peer
    from backend_lifecycle import wait

    host, actor, other = scene.host, scene.actor, scene.other
    host.env["CLI_CHAT_QQ"] = key()
    folder = host.work / "webui-config"
    folder.mkdir(exist_ok=True)
    secrets = folder / "command.secrets.json"
    canary, admin = "typed-canary-value", "/ai admin "

    def kept():
        """Each person's values by name. The id of a save is only for its delete."""
        saved = json.loads(secrets.read_text()) if secrets.exists() else {}
        return {person: {name: {"value": one["value"]} for name, one in names.items()} for person, names in saved.items()}

    def texts(name):
        return scene.rows("""SELECT v.version,v.purpose,v.body FROM skill_versions v JOIN skills s ON s.id=v.skill
                             WHERE s.name=? ORDER BY v.version""", name)

    def state(name):
        row, = scene.rows("SELECT version,status,common,pinned FROM skills WHERE name=?", name)
        return row

    with public_file() as site:
        media = f"\n[media]\ndownload_origins={json.dumps([site['origin']])}\n"
        host.config.write_text(host.base + media + f"""
[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="CLI_CHAT_QQ"
""")
        with host.running(), closing(Peer(f"127.0.0.1:{host.port}", "100", host.env["CLI_CHAT_QQ"])) as peer:
            wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
            chat = Chat(trial, scene, peer)

            with trial.run("own preferences"):
                for door in ("/ai ", admin):
                    empty = chat.ask(door + "preference")
                    check(empty == f"Person {actor} 暂无交互偏好。", "wrong empty list")
                    chat.proved(door + "preference")
                    check("无 → 中文" in chat.ask(door + "preference set language 中文"), "preference not set")
                    check(scene.rows("""SELECT f.person,v.body,d.kind FROM memory_facts f
                                        JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
                                        JOIN extract_fact_details d ON d.fact=f.id
                                        WHERE f.fact_key='language' AND f.status='active'""")
                          == [(actor, "中文", "preference")], "preference is no fact of its sender")
                    chat.proved(door + "preference set")
                    check(chat.ask(door + "preference list") == "language = 中文", "wrong list")
                    chat.proved(door + "preference list")
                    for text in (f"list user {other}", f"set user {other} language x", f"delete user {other} language"):
                        check("别人的记忆和偏好" in chat.ask(door + "preference " + text), "member named another person")
                    check(chat.ask(door + "preference list", 201) == f"Person {other} 暂无交互偏好。", "another's preference shown")
                    check("中文 → 无" in chat.ask(door + "preference delete language"), "preference not deleted")
                    check(chat.ask(door + "preference list") == empty, "preference kept")
                    chat.proved(door + "preference delete")

            with trial.run("own secrets"):
                check(chat.ask(f"/ai secret set DEPLOY_KEY {canary}") == "密钥已保存。请撤回平台上的原消息。", "secret refused")
                check(kept() == {actor: {"DEPLOY_KEY": {"value": canary}}}, "secret not saved for its sender alone")
                chat.proved("/ai secret set")
                check(chat.ask(admin + "secret delete DEPLOY_KEY", 201) == "没有这个名称的密钥。" and kept(),
                      "another person deleted a secret")
                check(chat.ask(admin + "secret list") == "DEPLOY_KEY  最近使用 未使用", "wrong secret names")
                check("密钥已删除" in chat.ask(admin + "secret delete DEPLOY_KEY"), "secret not deleted")
                from backend_lifecycle import wait
                wait(lambda: not kept(), "the file keeps a deleted secret")
                chat.proved(admin + "secret delete")

            skill, title = admin + "skill ", "w17-note"
            with trial.run("skills"):
                check("没有 → 第 1 版" in chat.ask(skill + f"new {title} when a fixture note is due\nstep one", 201), "not taught")
                check(texts(title) == [(1, "when a fixture note is due", "step one")] and state(title) == (1, "active", 0, 0),
                      "wrong first version")
                chat.proved(skill + "new")
                for command in ("list", ""):
                    check(title in chat.ask((skill + command).strip(), 201), "taught skill not listed")
                    chat.proved((skill + command).strip())
                check(title in chat.ask(skill + "search fixture note", 201), "taught skill not found")
                chat.proved(skill + "search")
                shown = chat.ask(skill + "show " + title, 201)
                check("step one" in shown and "不增加任何权限" in shown, "wrong text")
                chat.proved(skill + "show")
                for text in ("show " + title, "history " + title, "edit " + title + " 1 stolen", "retire " + title):
                    check("没有“" + title + "”这个技能" in chat.ask(skill + text), "unapproved skill disclosed")
                check(title not in chat.ask(skill + "list") and title not in chat.ask(skill + "search fixture note"),
                      "unapproved skill listed to another person")
                for text in ("pin", "approve", "export", "delete"):
                    check("只限超级管理员" in chat.ask(skill + f"{text} {title}", 201), "member ran an administrator's command")
                check("第 1 版 → 第 2 版" in chat.ask(skill + f"edit {title} 1\nstep two", 201), "not edited")
                check("没有覆盖" in chat.ask(skill + f"edit {title} 1\nstale", 201), "stale edit accepted")
                check([row[2] for row in texts(title)] == ["step one", "step two"], "wrong versions")
                chat.proved(skill + "edit", stale_edit_refused=True)
                check("第 2 版 → 第 3 版" in chat.ask(skill + f"rollback {title} 1", 201), "not rolled back")
                check([row[2] for row in texts(title)] == ["step one", "step two", "step one"], "rollback lost a version")
                chat.proved(skill + "rollback")
                history = chat.ask(skill + "history " + title, 201)
                check(all(f"第 {n} 版，" in history for n in (1, 2, 3)), "wrong history")
                chat.proved(skill + "history")
                check("已退役" in chat.ask(skill + "retire " + title, 201) and state(title)[1] == "retired", "not retired")
                chat.proved(skill + "retire")
                check("使用中" in chat.ask(skill + "restore " + title, 201) and state(title)[1] == "active", "not restored")
                chat.proved(skill + "restore")

                host.op("person", "set-admin", actor, "true")
                check("所有对话通用" in chat.ask(skill + "approve " + title) and state(title)[2] == 1, "not approved")
                chat.proved(skill + "approve")
                check("只限超级管理员" in chat.ask(skill + f"edit {title} 3 stolen", 201), "teacher changed a common skill")
                check("不固定 → 固定" in chat.ask(skill + "pin " + title) and state(title)[3] == 1, "not pinned")
                chat.proved(skill + "pin")
                exported = chat.ask(skill + "export " + title)
                check(exported.startswith("---\nname: w17-note\n") and exported.rstrip().endswith("step one"), "wrong export")
                chat.proved(skill + "export")

                asked = chat.confirm(skill + "delete " + title)
                chat.ask(skill + f"edit {title} 3 a changed purpose")
                check("技能已变更" in chat.ask(f"确认 {asked}") and len(texts(title)) == 4, "deleted an unseen version")
                asked = chat.confirm(skill + "delete " + title)
                check(chat.ask(f"确认 {asked}").startswith("已执行 skill delete。") and not texts(title), "not deleted")
                chat.proved(skill + "delete", stale_confirmation_refused=True)

                link = site["origin"] + "/SKILL.md"
                check("请单独回复" not in chat.ask(skill + "install http://127.0.0.1:9/SKILL.md"), "private address read")
                asked = chat.confirm(skill + "install " + link)
                review = scene.answer(asked)
                check(link in review and SKILL.strip() in review and not texts("w17-weekly"), "installed or not shown whole")
                site["text"] = SKILL.replace("fixture", "replaced")
                check(chat.ask(f"确认 {asked}").startswith("已执行 skill install。"), "not installed")
                check(texts("w17-weekly") == [(1, "when a weekly summary is due", "# Weekly\nRead the fixture calendar.")]
                      and site["asked"] == ["/SKILL.md"], "installed another text than was shown")
                chat.proved(skill + "install", changed_source_ignored=True)

            with trial.run("another's preferences"):
                check("无 → brief" in chat.ask(admin + f"preference set user {other} tone brief"), "not set for the person")
                check(chat.ask(admin + f"preference list user {other}") == "tone = brief"
                      and chat.ask("/ai preference list", 201) == "tone = brief"
                      and "tone" not in chat.ask(admin + "preference list"), "wrong person")
                check("别人的记忆和偏好" in chat.ask(f"/ai preference delete user {other} tone"), "self path took a person")
                check("brief → 无" in chat.ask(admin + f"preference delete user {other} tone"), "not deleted")

        # Groups and repeated messages, without the platform.
        host.config.write_text(host.base + media)
        with host.running(), trial.run("personal places"):
            check(scene.answer(scene.send(f"/ai secret set DEPLOY_KEY {canary}", group="700")["event"])
                  .startswith("只接受本人私聊设置密钥，未保存。") and not kept(), "secret taken in a group")
            for text in ("/ai preference list", admin + "secret list"):
                check("只在私聊里返回" in scene.answer(scene.send(text, group="700")["event"]), "private list in a group")
            for text, count in ((admin + "skill new w17-twice when repeated\nonce",
                                 "SELECT count(*) FROM skill_versions v JOIN skills s ON s.id=v.skill WHERE s.name='w17-twice'"),
                                ("/ai preference set twice yes",
                                 "SELECT count(*) FROM memory_versions v JOIN memory_facts f ON f.id=v.fact WHERE f.fact_key='twice'")):
                source = key()
                first = scene.send(text, source=source)["event"]
                answer = scene.answer(first)
                again = scene.send(text, source=source)["event"]
                check(again == first and scene.answer(again) == answer and scene.rows(count) == [(1,)], "repeated message ran twice")
        held = b"".join(path.read_bytes() for path in host.data.glob("core.sqlite*"))
        check(canary.encode() not in held, "typed secret in the database")


@contextmanager
def night_model():
    """The model of the night on loopback. It joins what it is shown; a held or broken call is chosen by the scene."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    state = dict(calls=[], hold=False, broken=0, vectors=0)
    accepted, release = threading.Event(), threading.Event()

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/embeddings"):
                state["vectors"] += len(body["input"])
                return self.reply(dict(data=[dict(index=n, embedding=[1, 0]) for n in range(len(body["input"]))],
                                       usage=dict(prompt_tokens=1)))
            data, _ = json.JSONDecoder().raw_decode(body["messages"][-1]["content"])
            broken = False
            # Distillation can include both events and memories. Answer the requested
            # output schema, not a task guessed from overlapping input keys.
            function = body["tools"][0]["function"]
            fields = function["parameters"]["properties"]
            if "episodes" in fields:
                kind, answer = "reflect", dict(episodes=[dict(title="a talk", importance=3, passages=[
                    dict(evidence_refs=[row["ref"]], content="I heard: " + row["rendered"]) for row in data["events"]])])
            elif "actions" in fields:
                refs = [row["ref"] for row in data["memories"]]
                kind, answer = "cluster", dict(actions=[dict(operation="merge", source_refs=refs, anchor_ref=refs[0])])
            elif "memories" in fields:
                kind, answer = "distill", dict(memories=[])
            elif "entries" in fields:
                kind, answer = "profile", dict(entries=[], topics=[])
            elif "selected" in fields:
                kind, answer = "select", dict(selected=[])
            else:
                raise ValueError("unknown night task")
            state["calls"].append((kind, data))
            if kind in ("reflect", "cluster") and state["broken"]:
                state["broken"] -= 1
                broken = True
            if kind == "cluster" and state["hold"]:
                accepted.set()
                release.wait(40)
            self.reply(dict(choices=[dict(index=0, finish_reason="tool_calls", message=dict(role="assistant", content=None,
                tool_calls=[dict(id="call-1", type="function", function=dict(name=function["name"],
                    arguments=json.dumps(dict(actions="broken", episodes="broken") if broken else answer)))]))],
                usage=dict(prompt_tokens=9, completion_tokens=3, total_tokens=12)))

        def reply(self, value):
            raw = json.dumps(value).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except ConnectionError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", state, accepted, release
        finally:
            release.set()
            server.shutdown()


NIGHT_PAIRS = dict(tea=("drinks green tea mornings", "drinks green tea evenings"),
                   boat=("repairs wooden sailboat lisbon", "repairs wooden sailboat porto"),
                   maps=("collects railway maps vienna", "collects railway maps prague"),
                   chess=("studies endgame puzzles breakfast", "studies endgame puzzles supper"))


def night_memories(scene, actor, event):
    """What an extraction would have made of one private message, written while the Host is down."""
    rows = [(f"{key}-{n}", key, body) for key, pair in NIGHT_PAIRS.items() for n, body in enumerate(pair)]
    with closing(sqlite3.connect(scene.host.data / "core.sqlite")) as db:
        entry, = db.execute("SELECT entry_id FROM events WHERE id=?", (event,)).fetchone()
        db.execute("INSERT INTO executions(id,source,original_actor,state) VALUES('night-seed',?,?,'completed')", (event, actor))
        for name, key, body in [*rows, ("past", "visit", "stays until yesterday")]:
            until = "2020-01-01T00:00:00Z" if name == "past" else None
            db.execute("""INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status)
                          VALUES(?,'person',?,'subject',?,'night-seed','active')""", (name, actor, key))
            db.execute("""INSERT INTO memory_versions(fact,revision,body,confidence,execution)
                          VALUES(?,1,?,0.8,'night-seed')""", (name, body))
            db.execute("""INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode,valid_until)
                          VALUES(?,'preference','preference',3,?,?)""", (name, "temporary" if until else "persistent", until))
            db.execute("""INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)
                          VALUES(?,'event',?,?,?,?,'night-seed',?,'a talk')""", (name, str(event), "v" + name, entry, actor, event))
        db.commit()
    return {name: number for number, name in scene.rows("SELECT number,id FROM memory_facts")}


def night(trial, scene, ext):
    """The memory's own work steered from chat, with the image's upkeep plugin and a loopback model."""
    import re
    import time
    import tomllib
    from peer import Peer
    from backend_lifecycle import wait

    host, actor = scene.host, scene.actor
    memory = "/ai admin memory "
    host.env["CLI_CHAT_QQ"] = key()
    jobs = host.work / "upkeep"
    jobs.mkdir(mode=0o700)
    text = (ext / "plugins/env/python/deploy/yuki-plugins.toml").read_text()
    spec, = [row for row in tomllib.loads(text)["plugins"] if row["id"] == "memory-upkeep"]
    check(spec.pop("maintenance") == {"automatic": True}, "the image's upkeep is not automatic")
    spec["program"] = sys.executable
    for name in ("args", "erasure_args"):
        spec[name] = [*spec[name][:-1], str(ext / "plugins/memory-maintenance/python/worker.py")]
    declared = host.work / "bundled.toml"
    declared.write_text("[[plugins]]\n" + "\n".join(f"{k}={json.dumps(v)}" for k, v in spec.items())
                        + "\n[plugins.maintenance]\nautomatic=true\n")
    host.env.update(YUKI_BUNDLED_PLUGINS=str(declared), YUKI_MEMORY_WORKFLOW_JOBS=str(jobs),
                    MEMORY_SELF_REFLECTION_QUIET_SECONDS="0")

    def run(identity):
        return scene.rows("SELECT state,phase,calls FROM memory_upkeep_runs WHERE id=?", identity)[0]

    def status(*names):
        found = dict(scene.rows("SELECT f.id,s.status FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id"))
        return [found[name] for name in names]

    def talk(words):
        return host.op("ingress", "record", json.dumps(dict(source=key(), account=scene.users[0], bot_stage=scene.bot,
            observed=200, occurred=200, kind="message", segments=[dict(type="text", text=words)])))["event"]

    def failure(phase, chat, identity):
        error = ReplyFailure(phase, chat.number, chat.event, None, None, AssertionError())
        error.diagnostic.pop("parts")
        error.diagnostic.pop("skipped")
        error.diagnostic.update(calls=run(identity)[2], clusters=len(clusters()),
                                reflections=sum(kind == "reflect" for kind, _ in calls),
                                pending=state["broken"], unavailable=scene.rows(
                                    "SELECT count(*) FROM memory_upkeep_items WHERE run=? AND reason='unavailable'",
                                    identity)[0][0])
        return error

    def ended(identity, seconds=90):
        until = time.monotonic() + seconds
        while run(identity)[0] == "running":
            check(time.monotonic() < until, "the run does not end")
            time.sleep(.1)
        return run(identity)[0]

    @contextmanager
    def online(**kw):
        with host.running(**kw), closing(Peer(f"127.0.0.1:{host.port}", "100", host.env["CLI_CHAT_QQ"])) as peer:
            wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
            chat = Chat(trial, scene, peer)
            chat.number += online.used
            online.used += 200
            yield chat
    online.used = 0

    with night_model() as (url, state, accepted, release):
        calls = state["calls"]
        clusters = lambda: [data for kind, data in calls if kind == "cluster"]
        host.config.write_text(host.base + f"""
[main]
endpoint="{url}/chat/completions"
model="fixture"
name="Yuki"
merge_ms=0
root_slots=8
max_input_units=4000000
max_output=4096
[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="CLI_CHAT_QQ"
""")
        # Tonight's own runs come first: there is nothing to do yet, and what follows was asked for by a person.
        with host.running():
            host.op("person", "set-admin", actor, "true")
            first = talk("a talk")
            wait(lambda: len(scene.rows("SELECT 1 FROM memory_upkeep_runs WHERE completed_at IS NOT NULL")) == 2,
                 "tonight's own runs")
        calls.clear()
        numbers = night_memories(scene, actor, first)
        entries = scene.rows("SELECT kind,count(*) FROM memory_upkeep_runs GROUP BY kind ORDER BY kind")

        with online() as chat:
            with trial.run("night refusals"):
                some = key()
                for text in ("merge 1 2", "resolve 1 2", "index rebuild", "embedding rebuild", "embedding purge-old",
                             "maintenance run", "self-reflection run", "self-reflection retry 1", "dream status " + some,
                             "dream show " + some, "dream plan", "dream preview " + some + " 1", "dream start " + some,
                             "dream cancel " + some, "dream resume " + some, "dream retry " + some, "dream rollback run " + some):
                    check("只限超级管理员" in chat.ask(memory + text, 201), "a member steered the memory")
                check(scene.rows("SELECT kind,count(*) FROM memory_upkeep_runs GROUP BY kind ORDER BY kind") == entries
                      and set(status(*numbers)) == {"active"} and not calls, "a refused command did something")
                for text in ("dream status " + some, "dream show " + some, "dream cancel " + some, "dream start " + some):
                    check("Dream 任务" in chat.ask(memory + text), "an unknown run was not refused")
                check("用法：" in chat.ask(memory + "dream rollback"), "a rollback without a name was accepted")

            with trial.run("memory joining"):
                left, right = numbers["chess-0"], numbers["chess-1"]
                check("失效 1 条" in chat.ask(memory + f"resolve {left} {right}")
                      and status("chess-0", "chess-1") == ["active", "retracted"], "contradiction not settled")
                chat.proved(memory + "resolve", retracted=1)
                chat.data(memory + "restore chess-1")
                check(status("chess-1") == ["active"], "a settled memory does not come back")
                proofs = "SELECT count(*) FROM memory_evidence WHERE fact='chess-0'"
                own, = scene.rows(proofs)[0]
                check(f"已合并到事实 #{left}" in chat.ask(memory + f"merge {right} {left}")
                      and status("chess-0", "chess-1") == ["active", "superseded"]
                      and scene.rows(proofs)[0][0] > own, "memories not joined with their evidence")
                given = scene.rows(proofs)
                chat.proved(memory + "merge", evidence=given[0][0])
                chat.post(memory + f"merge {right} {left}", 200, chat.number)
                check(chat.ask("/ai ping").startswith("pong") and scene.rows(proofs) == given, "repeated message joined twice")
                foreign = chat.data(memory + f"add user {scene.other} fixture blue bicycle")["fact"]
                other, = scene.rows("SELECT number FROM memory_facts WHERE id=?", foreign)[0]
                check("不同" in chat.ask(memory + f"merge {left} {other}")
                      and "不同" in chat.ask(memory + f"resolve {left} {other}")
                      and status("chess-0", foreign) == ["active", "active"], "two people's memories were joined")

            with trial.run("memory maintenance"):
                check(chat.ask(memory + "maintenance run") == "记忆生命周期维护完成，更新 1 条事实。"
                      and status("past") == ["retracted"], "past memory kept")
                chat.proved(memory + "maintenance run", expired=1)
                check("更新 0 条" in chat.ask(memory + "maintenance run"), "maintenance is not settled")
                count, = scene.rows("SELECT count(*) FROM memory_facts WHERE status='active'")[0]
                check(chat.ask(memory + "index rebuild") == f"记忆索引已重建：事实 {count}，索引 {count}，缺失 0，孤儿 0。",
                      "index not rebuilt")
                chat.proved(memory + "index rebuild", indexed=count)

            with trial.run("dream plan"):
                before = status(*numbers)
                text = chat.ask(memory + "dream plan")
                identity, found = re.match(r"Dream 计划 (\S+)：正式记忆 \d+，候选簇 (\d+)", text).groups()
                check(found == "3" and run(identity) == ("planned", "clusters", 0) and not clusters(), "wrong plan")
                chat.post(memory + "dream plan", 200, chat.number)
                check(chat.ask("/ai ping").startswith("pong")
                      and scene.rows("SELECT count(*) FROM memory_upkeep_runs WHERE state='planned'") == [(1,)], "planned twice")
                chat.proved(memory + "dream plan", groups=3, calls=0)
                groups = [n for n, in scene.rows("SELECT number FROM memory_upkeep_items WHERE run=? ORDER BY ordinal", identity)]

            with trial.run("dream preview"):
                asked = memory + f"dream preview {identity} {groups[0]}"
                scene.answer(scene.send(asked, group="700")["event"])
                check(scene.rows("SELECT 1 FROM memory_upkeep_items WHERE preview IS NOT NULL") == [], "previewed in a group")
                text = chat.ask(asked)
                item, = scene.rows("""SELECT state,preview,reason FROM memory_upkeep_items
                                      WHERE run=? AND number=?""", identity, groups[0])
                if item != ("open", "ready", None) or len(clusters()) != 1 or run(identity)[2] != 1:
                    error = failure("dream preview", chat, identity)
                    error.diagnostic.update(ready=item[1] == "ready", opened=item[0] == "open",
                                            not_sent=item[2] == "not_sent", changed=item[2] == "changed",
                                            unknown=item[2] == "reply_unknown", invalid=item[2] == "unreadable")
                    raise error
                check("尚未写入" in text, "preview did not state it was read-only")
                check("merge" in text, "preview did not show the proposed merge")
                check(chat.ask(asked) == text and len(clusters()) == 1, "the same preview was bought twice")
                check(status(*numbers) == before and run(identity)[0] == "planned", "a preview changed memory")
                chat.proved(memory + "dream preview", calls=1, group_refused=True)

            with trial.run("dream start and cancel"):
                state["hold"] = True
                check(chat.ask(memory + "dream start " + identity).startswith(f"Dream 任务 {identity} 已进入 running。"), "not started")
                wait(accepted.is_set, "the second group was not asked about")
                check(len(clusters()) == 2 and status(*numbers).count("superseded") == 2, "the preview was not used")
                chat.proved(memory + "dream start", paid_again=0)
                check(chat.ask(memory + "dream cancel " + identity).startswith("Dream 任务已取消。"), "not cancelled")
                state["hold"] = False
                release.set()
                time.sleep(7)
                check(run(identity)[0] == "cancelled" and len(clusters()) == 2, "a cancelled run asked again")
                chat.proved(memory + "dream cancel", later_calls=0)
                check("[cancelled]" in chat.ask(memory + "dream status " + identity), "wrong status")
                chat.proved(memory + "dream status")

        # A failed cancellation check must not leave a blocked fixture request
        # behind or let its acceptance satisfy the next scenario.
        state["hold"] = False
        release.set()
        accepted.clear()
        with online(interrupt=True) as chat:
            with trial.run("dream resume"):
                check(run(identity)[0] == "cancelled" and len(clusters()) == 2, "a restart went on by itself")
                release.clear()
                state["hold"] = True
                check("已进入 running" in chat.ask(memory + "dream resume " + identity), "not resumed")
                chat.proved(memory + "dream resume")
                wait(accepted.is_set, "the third group was not asked about")
                check(len(clusters()) == 3 and status(*numbers).count("superseded") == 3, "a known answer was bought again")
        state["hold"] = False
        release.set()

        with online() as chat:
            with trial.run("dream retry"):
                check(ended(identity) == "partial_failed" and len(clusters()) == 3, "an interrupted call was bought again")
                check("结果未知 1" in chat.ask(memory + "dream status " + identity), "unknown call not shown")
                check("没有可以重试的组" in chat.ask(memory + "dream retry " + identity)
                      and len(clusters()) == 3, "an unknown call was retried")

            with trial.run("dream history"):
                rows = chat.data(memory + "dream list")["runs"]
                check([r["state"] for r in rows if r["id"] == identity] == ["partial_failed"], "run not listed")
                text = chat.ask(memory + "dream show " + identity)
                check("operation " in text and not any(body in text for pair in NIGHT_PAIRS.values() for body in pair),
                      "a run was shown with its text")
                chat.proved(memory + "dream show", private_text=False)

            with trial.run("dream rollback"):
                newest, oldest = [n for n, in scene.rows("SELECT id FROM memory_upkeep_operations ORDER BY id DESC")]
                check(chat.ask(memory + f"dream rollback operation {newest}") == "Dream operation 已回滚。"
                      and status(*numbers).count("superseded") == 2, "operation not taken back")
                kept, = scene.rows("""SELECT f.id FROM memory_equivalences q JOIN memory_facts f ON f.id=q.target
                                      WHERE q.execution IN(SELECT execution FROM memory_upkeep_items)""")[0]
                chat.data(memory + f"update {kept} fixture correction")
                standing = scene.rows("SELECT id,revision,status FROM memory_facts ORDER BY id")
                check(f"停在 operation {oldest}" in chat.ask(memory + "dream rollback run " + identity)
                      and scene.rows("SELECT id,revision,status FROM memory_facts ORDER BY id") == standing,
                      "a rollback went over a later change")
                chat.proved(memory + "dream rollback", stopped_by_later_change=True)

            with trial.run("dream known failure"):
                # Of a second plan the model answers one group twice in no usable form: that one is asked again.
                state["broken"] = 2
                text = chat.ask(memory + "dream plan")
                second = re.match(r"Dream 计划 (\S+)：", text).group(1)
                chat.ask(memory + "dream start " + second)
                check(ended(second) == "partial_failed", "an unusable answer was applied")
                bought = len(clusters())
                check("已进入 running" in chat.ask(memory + "dream retry " + second), "not retried")
                check(ended(second) == "completed" and len(clusters()) == bought + 1, "wrong retry")
                chat.proved(memory + "dream retry", bought=1, unknown_retried=False)

            with trial.run("self-reflection"):
                talk("fixture talk about lighthouses")
                state["broken"] = 2
                text = chat.ask(memory + "self-reflection run")
                third = re.match(r"Self Reflection (\S+) 已开始", text).group(1)
                check(ended(third) == "partial_failed", "an unusable reflection was applied")
                if state["broken"] or run(third)[2] < 2:
                    raise failure("reflection repair", chat, third)
                chat.proved(memory + "self-reflection run")
                text = chat.ask(memory + "self-reflection status " + third)
                check("[partial_failed]" in text and "lighthouses" not in text, "wrong reflection status")
                batch, = scene.rows("SELECT number FROM memory_upkeep_items WHERE run=? AND state='failed'", third)[0]
                check(chat.ask(memory + f"self-reflection retry {batch}") == "已登记原批次重试，保留预算和回执。", "not retried")
                if ended(third) != "completed":
                    raise failure("reflection retry", chat, third)
                check(scene.rows(
                    "SELECT count(*) FROM memory_versions v JOIN memory_facts f ON f.id=v.fact WHERE f.kind='self' AND v.body LIKE '%lighthouses%'")
                      != [(0,)], "the batch was not read")
                chat.proved(memory + "self-reflection retry", batch=batch)
                check("没有可重试" in chat.ask(memory + f"self-reflection retry {batch}"), "retried what was read")

        # The vectors of the same memories: asking for them all again is confirmed first.
        plain = host.config.read_text()
        hybrid = re.sub(r'mode\s*=\s*"lexical-only"', 'mode="hybrid"\n[memory.embedding]\nprovider="openai_compatible"\n'
                        f'model="fixture"\nbase_url="{url}"\ndimensions=2', plain)
        check(hybrid != plain, "no memory mode to change")
        host.config.write_text(hybrid)
        active, = scene.rows("SELECT count(*) FROM memory_facts WHERE status='active'")[0]
        covered = lambda: dict(scene.rows("SELECT profile,count(*) FROM fact_vectors GROUP BY profile"))
        with online() as chat:
            with trial.run("embedding doctor"):
                wait(lambda: list(covered().values()) == [active], "vectors missing")
                bought = state["vectors"]
                answer = chat.ask(memory + "embedding doctor")
                check("检查通过：2 维" in answer and "可能产生费用" in answer and state["vectors"] == bought + 1, "not tried")
                chat.proved(memory + "embedding doctor", requests=1)
                chat.post(memory + "embedding doctor", 200, chat.number)
                check(chat.ask("/ai ping").startswith("pong") and state["vectors"] == bought + 1, "a repeat was paid again")
            with trial.run("semantic setting"):
                name = "/ai admin config set memory.semantic_enabled "
                check("变更编号" in chat.ask(name + "false") and "变更编号" in chat.ask(name + "true"),
                      "search by meaning could not be turned on again")
            with trial.run("embedding rebuild"):
                wait(lambda: list(covered().values()) == [active], "vectors missing")
                bought = state["vectors"]
                check(f"重新排队 {active} 条" in chat.ask(memory + "embedding rebuild"), "not queued")
                wait(lambda: list(covered().values()) == [active], "vectors not rebuilt")
                check(state["vectors"] == bought + active, "vectors bought more than once")
                chat.proved(memory + "embedding rebuild", vectors=active)
                # The same message once more is the same request.
                chat.post(memory + "embedding rebuild", 200, chat.number)
                check(chat.ask("/ai ping").startswith("pong") and list(covered().values()) == [active]
                      and state["vectors"] == bought + active, "a repeat was queued again")
            current, = covered()
        with closing(sqlite3.connect(host.data / "core.sqlite")) as db:
            db.execute("""INSERT INTO fact_vectors SELECT fact,?,purpose,dimension,content_hash,revision,vector
                          FROM fact_vectors WHERE profile=?""", ("a" * 64, current))
            db.commit()
        with online() as chat, trial.run("embedding purge"):
            check(chat.ask(memory + "embedding purge-old") == "已清理 1 个非当前 Embedding Profile。"
                  and covered() == {current: active}, "wrong vectors dropped")
            chat.proved(memory + "embedding purge-old", kept=active)


@contextmanager
def loopback_models():
    """A model endpoint on loopback: a fixed answer and a fixed model list."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    seen, bodies, down = [], [], set()

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, value):
            raw = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            seen.append(self.path)
            self.reply(dict(object="list", data=[dict(id="fixture-listed", object="model")]))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            bodies.append(body)
            seen.append(body["model"])
            if body["model"] in down:
                return self.send_error(503)
            self.reply(dict(choices=[dict(message=dict(role="assistant", content="OK"), finish_reason="stop")],
                            usage=dict(prompt_tokens=1, completion_tokens=1)))

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", seen, bodies, down
        finally:
            server.shutdown()
            thread.join()


def models(trial, scene):
    import tomllib
    from backend_lifecycle import wait
    host = scene.host
    document = host.data / "model_profiles.toml"
    admin = "/ai admin model"

    def ask(text, **kw):
        return scene.answer(scene.send(f"{admin} {text}".strip(), **kw)["event"])

    def saved():
        return tomllib.loads(document.read_text())

    def proved(*names, **detail):
        for name in names:
            trial.observe(f"{admin} {name}".strip(), "Rust ingress", **detail)

    def change(text, read, value):
        body = ask(text)
        check(body[:1] == "{" and json.loads(body)["change"]["effective"] == "已立即生效", "model change refused")
        check(read(saved()) == value, "model file unchanged")
        proved(text.split()[0], file_changed=True)

    def answering():
        """The model the next ordinary message is sent to: the first request that carries its text and the tools."""
        text = "fixture turn " + key()
        scene.send(text)
        found = lambda: [b["model"] for b in list(bodies)
                         if len(b.get("tools") or ()) > 3 and text in json.dumps(b["messages"])]
        return wait(found, "no model request for the message")[0]

    with loopback_models() as (url, seen, bodies, down):
        lines = ["schema_version = 3"]
        for name in ("head", "backup"):
            lines.append(f"""[profiles.{name}]
provider = "fixture"
protocol = "chat_completions"
base_url = "{url}"
api_key_env = "MODEL_FIXTURE_KEY"
model = "{name}-model"
timeout_seconds = 10.0
max_retries = 0
default_temperature = 0.4
default_max_output_tokens = 128
thinking_mode = "disabled"
capabilities = ["tools"]""")
        lines.append(f"""[semantic_observation.connections.observer]
provider = "openai_compatible"
endpoint = "{url}"
api_key_env = "MODEL_FIXTURE_KEY"
request_model = "observer-model"
""")
        lines.append("[routes]")
        lines += [f'{task} = "head"' for task in ("chat_agent", "memory_extraction", "memory_self_reflection",
                                                  "memory_dream", "plugin_agent_session", "utility_structured")]
        document.write_text("\n".join(lines) + "\n")
        secret = host.data / "model_profiles.secrets.json"
        secret.write_text(json.dumps(dict(version=1, keys=dict(MODEL_FIXTURE_KEY="fixture-canary"))))
        secret.chmod(0o600)
        host.config.write_text('model_profiles_file="model_profiles.toml"\n' + host.base + f"""
[main]
endpoint="{url}/chat/completions"
model="head-model"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2
""")
        with host.running():
            with trial.run("model reads"):
                listed = json.loads(ask("list"))
                check(set(listed["profiles"]) == {"head", "backup"} and url not in json.dumps(listed), "wrong list")
                check(json.loads(ask("")) == listed, "default list differs")
                proved("list", "")
                shown = json.loads(ask("show"))
                check(listed["routes"]["chat_agent"] == "head" and shown["main"]["profile"] == "head"
                      and shown["routes"]["chat_agent"] == ["head"], "wrong routes")
                proved("show")
                json.loads(ask("stats all"))
                proved("stats")
                before = document.read_bytes()
                for text in ("use backup", "inspect head", "test head", "delete backup"):
                    check("只限超级管理员" in ask(text), "member managed models")
                check(document.read_bytes() == before and not seen, "refused command had an effect")
            host.op("person", "set-admin", scene.actor, "true")
            with trial.run("model probes"):
                check(json.loads(ask("inspect head"))["model"] == "head-model", "wrong profile")
                proved("inspect")
                check(json.loads(ask("test head"))["ok"] is True and seen == ["head-model"], "wrong probe")
                proved("test", requests=1)
                probe_source, sent = key(), len(seen)
                for _ in range(2):
                    check(json.loads(ask("test backup", source=probe_source))["ok"] is True, "wrong probe")
                check(seen[sent:] == ["backup-model"], "a repeated message was sent twice")
                check("fixture-listed" in ask("discover head") and seen[-1] == "/v1/models", "wrong discovery")
                proved("discover", requests=1)
            with trial.run("model routes"):
                change("use backup", lambda d: d["routes"]["chat_agent"], "backup")
                change("route memory_dream backup", lambda d: d["routes"]["memory_dream"], "backup")
                change("add extra head extra-model", lambda d: d["profiles"]["extra"]["model"], "extra-model")
                change("edit extra timeout_seconds 12.5", lambda d: d["profiles"]["extra"]["timeout_seconds"], 12.5)
                asked = scene.send(admin + " delete extra")["event"]
                check("确认" in scene.answer(asked) and "extra" in saved()["profiles"], "deleted without confirmation")
                scene.send(f"确认 {asked}", other=True)
                check("extra" in saved()["profiles"], "another person confirmed")
                check(scene.answer(scene.send(f"确认 {asked}")["event"]).startswith("已执行 model delete。"),
                      "delete not confirmed")
                check("extra" not in saved()["profiles"], "profile kept")
                proved("delete", confirmed=asked)
            with trial.run("model switch"):
                check(saved()["fallbacks"]["chat_agent"] == ["head"], "the old main is no fallback")
                check(answering() == "backup-model", "the change did not reach the next request")
                check(len(bodies[-1].get("tools") or ()) > 3, "tried without tools")
                tried, = [b for b in bodies if b["model"] == "backup-model" and "Reply OK." in json.dumps(b["messages"])][-1:]
                turn, = [b for b in bodies if b["model"] == "backup-model" and "fixture turn" in json.dumps(b["messages"])][-1:]
                check(tried["tools"] == turn["tools"], "tried with other tools than a chat has")
                before, sent = document.read_bytes(), len(seen)
                check("已经是主模型" in ask("use backup") and seen[sent:] == [], "the same model was tried again")
                down.add("head-model")
                check("试连失败" in ask("use head") and document.read_bytes() == before, "switched to a model that is down")
                down.clear()
                check("只限超级管理员" in ask("fallback none", other=True), "member changed the fallback")
                check("聊天用 model use" in ask("route chat_agent head"), "chat model routed without a trial")
                check("主模型" in ask("fallback backup") and "两次" in ask("fallback head head"), "wrong fallback accepted")
                check(document.read_bytes() == before, "refused command had an effect")
                sent = len(seen)
                body = json.loads(ask("rollback"))
                check(body["change"]["to"] == "head" and seen[sent:] == [], "rollback asked a model")
                check(saved()["routes"]["chat_agent"] == "head" and "chat_agent" not in saved().get("fallbacks", {}),
                      "wrong rollback")
                check(answering() == "head-model", "rollback did not reach the next request")
                proved("rollback", next_model="head-model")
                proved("use", next_model="backup-model")
                sent = len(seen)
                json.loads(ask("fallback backup"))
                check(saved()["fallbacks"]["chat_agent"] == ["backup"] and seen[sent:] == ["backup-model"], "wrong fallback")
                down.add("head-model")
                sent = len(seen)
                answering()
                wait(lambda: "backup-model" in seen[sent:], "the fallback was not asked")
                down.clear()
                proved("fallback", asked_after_main=True)
                json.loads(ask("fallback none"))
                check("chat_agent" not in saved().get("fallbacks", {}), "fallback kept")
            with trial.run("model options"):
                change("thinking head off", lambda d: d["profiles"]["head"]["thinking_enabled"], False)
                change("unset head thinking_enabled", lambda d: d["profiles"]["head"].get("thinking_enabled"), None)
                change("effort head high", lambda d: d["profiles"]["head"]["reasoning_effort"], "high")
                listed = json.loads(ask("options head"))
                check("timeout_seconds" in listed["edit"] and "timeout_seconds" not in listed["unset"], "wrong options")
                proved("options")
                before = document.read_bytes()
                for text in ("edit head base_url http://127.0.0.1/", "edit head timeout_seconds soon",
                             "edit head tool_image_media_resolution high", "unset head model", "edit missing model x",
                             "edit head capabilities none"):
                    check(ask(text)[:1] != "{", "wrong edit accepted")
                check(document.read_bytes() == before, "refused edit had an effect")
            with trial.run("model undo"):
                undone = scene.answer(scene.send("/ai admin undo")["event"])
                check(undone[:1] == "{" and "reasoning_effort" not in saved()["profiles"]["head"], "edit not undone")
                trial.observe("/ai admin undo", "Rust ingress", undone="model effort")
                change("edit head default_temperature 0.6", lambda d: d["profiles"]["head"]["default_temperature"], 0.6)
                number, = scene.rows("SELECT max(id) FROM chat_changes")[0]
                change("edit head default_temperature 0.7", lambda d: d["profiles"]["head"]["default_temperature"], 0.7)
                check("version_conflict" in scene.answer(scene.send(f"/ai admin undo {number}")["event"]),
                      "a later change was overwritten")
                check(saved()["profiles"]["head"]["default_temperature"] == 0.7, "conflict had an effect")
                change("add gone head gone-model", lambda d: d["profiles"]["gone"]["model"], "gone-model")
                added, = scene.rows("SELECT max(id) FROM chat_changes")[0]
                json.loads(ask("fallback gone"))
                check("仍用于" in ask(f"rollback {added}") and "gone" in saved()["profiles"], "a profile in use was deleted")
                json.loads(ask("rollback"))
                json.loads(ask(f"rollback {added}"))
                check("gone" not in saved()["profiles"], "a rollback did not delete the added profile")
                change("add spare head spare-model", lambda d: d["profiles"]["spare"]["model"], "spare-model")
                added, = scene.rows("SELECT max(id) FROM chat_changes")[0]
                change("edit spare model other-model", lambda d: d["profiles"]["spare"]["model"], "other-model")
                check("version_conflict" in ask(f"rollback {added}")
                      and saved()["profiles"]["spare"]["model"] == "other-model", "a changed profile was deleted")
                json.loads(scene.answer(scene.send("/ai admin undo")["event"]))
                json.loads(ask(f"rollback {added}"))
                check("spare" not in saved()["profiles"], "the profile as it was added was not deleted")
                change("add last head last-model", lambda d: d["profiles"]["last"]["model"], "last-model")
                last, = scene.rows("SELECT max(id) FROM chat_changes")[0]
                undo_source = key()
                for _ in range(2):
                    json.loads(scene.answer(scene.send("/ai admin undo", source=undo_source)["event"]))
                check("last" not in saved()["profiles"], "an undo did not delete the added profile")
                kept = saved()["profiles"]
                json.loads(scene.answer(scene.send("/ai admin undo")["event"]))
                check(saved()["profiles"].pop("last")["model"] == "last-model", "a deletion was not undone")
                json.loads(scene.answer(scene.send("/ai admin undo")["event"]))
                check(saved()["profiles"] == kept, "an undone deletion could not be made again")
                change("add last head last-model", lambda d: d["profiles"]["last"]["model"], "last-model")
                check("version_conflict" in ask(f"rollback {last}") and "last" in saved()["profiles"],
                      "a profile made anew was deleted by the number of the first")
                json.loads(scene.answer(scene.send("/ai admin undo")["event"]))
                check(saved()["profiles"] == kept, "the profile made anew was kept")
            with trial.run("model stale confirmation"):
                change("add stale head stale-model", lambda d: d["profiles"]["stale"]["model"], "stale-model")
                asked = scene.send(admin + " delete stale")["event"]
                scene.answer(asked)
                change("edit stale model other-model", lambda d: d["profiles"]["stale"]["model"], "other-model")
                check("version_conflict" in scene.answer(scene.send(f"确认 {asked}")["event"]), "stale review confirmed")
                check("stale" in saved()["profiles"], "a changed configuration was deleted")
                check("仍用于" in ask("delete head"), "a model in use was offered for deletion")
            with trial.run("model connections"):
                check(json.loads(ask("keys"))["model"]["head"] == "已保存", "wrong key state")
                proved("keys", values_shown=False)
                check("custom" not in json.loads(ask("provider")) and "deepseek" in json.loads(ask("provider")), "wrong presets")
                change(f"provider night custom night-model chat_completions {url}",
                       lambda d: d["profiles"]["night"]["base_url"], url)
                check("MODEL_FIXTURE_KEY" not in json.dumps(saved()["profiles"]["night"]), "a custom address got a key")
                wanted = dict(profiles=dict(dawn=dict(base_url=url, protocol="chat_completions", model="dawn-model")),
                              routes=dict(memory_dream="dawn"))
                body = json.loads(ask("apply " + json.dumps(wanted)))
                check(body["change"]["to"]["model.dawn"]["model"] == "dawn-model"
                      and saved()["routes"]["memory_dream"] == "dawn", "not applied")
                proved("apply", routed="memory_dream")
                before = document.read_bytes()
                check("聊天" in ask("apply " + json.dumps(dict(routes=dict(chat_agent="dawn")))), "chat routed by apply")
                check(document.read_bytes() == before, "refused apply had an effect")
                found = json.loads(ask("inventory"))
                check(found["saved"]["model.dawn"]["base_url"] == url and found["trigger"], "wrong inventory")
                proved("inventory")
                change("search profile head backup bridge", lambda d: d["profiles"]["head"]["search_connection"], "backup")
                check("Tavily" in ask("search backend tavily"), "retired search accepted")
                check(set(json.loads(ask("connection"))) >= {"embedding", "vision", "asr"}, "wrong connections")
                proved("connection", read_only=True)
                check("不起作用" in ask("connection add vision head seeing-model"), "a connection without effect was saved")
                check("route" in json.loads(ask("semantic")) and "不起作用" in ask("semantic use other"), "wrong semantic answer")
                proved("semantic", read_only=True)
                check(json.loads(ask("plan"))["accounts"] == [], "invented account")
                proved("plan", accounts=0)
                before = document.read_bytes()
                for text in ("account work 1 08:00 UTC", "bind head work", "limit work 5", "rates head auto"):
                    check("不能登录 ChatGPT 订阅" in ask(text), "a plan account was accepted")
                check(document.read_bytes() == before, "refused command had an effect")
            with trial.run("model images"):
                check(json.loads(ask("image"))["mode"] == "auto", "wrong image mode")
                change("add paint head paint-model image_generation", lambda d: d["profiles"]["paint"]["capabilities"], [])
                change("route image_generation paint", lambda d: d["routes"].get("image_generation"), "paint")
                shown = json.loads(ask("image"))
                check(shown["mode"] == "explicit" and shown["chain"][0]["profile"] == "paint", "route not in force")
                proved("image", route="paint")
                change("route image_generation auto", lambda d: d["routes"].get("image_generation"), None)
                check(json.loads(ask("image"))["mode"] == "auto", "route kept")
            typed = []

            def give(text, **kw):
                """One `/ai secret` message with a value no other message has. Its answer never repeats it."""
                typed.append(f"typed-canary-{len(typed)}")
                answer = scene.answer(scene.send(f"/ai secret {text} {typed[-1]}", **kw)["event"])
                check(answer.endswith("请撤回平台上的原消息。") and typed[-1] not in answer, "wrong reminder")
                return answer

            with trial.run("model keys"):
                kept = document.read_bytes(), secret.read_bytes()
                check("只限超级管理员" in give("model head", other=True), "member saved a model key")
                check(give("model head", group="700").startswith("只接受本人私聊设置密钥，未保存。"), "saved in a group")
                check("没有这项配置" in give("model missing"), "unknown profile accepted")
                check((document.read_bytes(), secret.read_bytes()) == kept, "refused key had an effect")
                for action, line, read in (
                        ("model", "head", lambda d: d["profiles"]["head"]),
                        ("provider", f"second custom second-model chat_completions {url}", lambda d: d["profiles"]["second"]),
                        ("auto", f"{url}/chat/completions auto-model", lambda d: d["profiles"]["custom"]),
                        ("semantic", "observer", lambda d: d["semantic_observation"]["connections"]["observer"]),
                        ("embedding", f"{url} embedding-model 8", lambda d: d["embedding"]),
                        ("connection", "embedding", lambda d: d["embedding"])):
                    check(give(f"{action} {line}").startswith("密钥已保存"), "key refused: " + action)
                    alias = read(saved())["api_key_env"]
                    check(alias.startswith("YUKI_PRIVATE_")
                          and json.loads(secret.read_text())["keys"][alias] == typed[-1], "key not saved: " + action)
                    trial.observe("/ai secret " + action, "Rust ingress", private_alias=True, member_refused=True,
                                  group_refused=True)
                check(saved()["profiles"]["custom"]["base_url"] == url
                      and saved()["embedding"]["dimensions"] == 8, "wrong connection")
                check(json.loads(secret.read_text())["keys"]["MODEL_FIXTURE_KEY"] == "fixture-canary", "shared key replaced")
            envelopes = "".join(r[0] for r in scene.rows("SELECT envelope FROM events"))
            check(not any(value in envelopes for value in typed), "typed key in an event")
            raw = b"".join(p.read_bytes() for p in host.data.glob("core.sqlite*"))
            check(not any(value.encode() in raw for value in [*typed, "fixture-canary"])
                  and not list(host.data.glob(".profile-*")), "a key in the database, or a staged file left")
            probed = scene.send(f"{admin} test backup", source=probe_source)["event"]
            edited = scene.send(f"{admin} edit backup timeout_seconds 11.5")["event"]
            first = scene.answer(edited)
            check(saved()["profiles"]["backup"]["timeout_seconds"] == 11.5, "model file unchanged")
            json.loads(ask("edit head timeout_seconds 12.5"))
            undone = scene.send("/ai admin undo")["event"]
            back = scene.answer(undone)
            check(saved()["profiles"]["head"]["timeout_seconds"] != 12.5, "edit not undone")
            recorded = "SELECT command,target,before,after,detail FROM chat_changes WHERE source=?"
            changes = {event: scene.rows(recorded, str(event)) for event in (edited, undone)}
            check(all(len(rows) == 1 for rows in changes.values()), "a change without its record")
        # As if the process had stopped after both were done and before either answer was stored.
        with closing(sqlite3.connect(host.data / "core.sqlite")) as db:
            for event in (probed, edited, undone):
                db.execute("DELETE FROM operations WHERE operation_id=?", (f"memory-reply:{event}",))
                db.execute("DELETE FROM memory_command_events WHERE event=?", (event,))
                db.execute("UPDATE chat_commands SET state='pending' WHERE event=?", (event,))
                # The record of a change is written with its answer.
                db.execute("DELETE FROM chat_changes WHERE source=?", (str(event),))
            db.commit()
        kept, sent = document.read_bytes(), len(seen)
        with host.running(), trial.run("model restart"):
            check(scene.answer(edited) == first and document.read_bytes() == kept, "a finished edit was not recognised")
            check(scene.answer(undone) == back and document.read_bytes() == kept, "a finished undo was not recognised")
            check({event: scene.rows(recorded, str(event)) for event in changes} == changes, "a change was not recorded whole")
            check("试连之后变过" in scene.answer(probed) and seen[sent:] == [],
                  "a trial of another configuration counted, or was paid again")
        stored = "".join(r[0] for r in scene.rows("SELECT payload FROM operations WHERE operation_id LIKE 'memory-reply:%'"))
        check("fixture-canary" not in stored, "model key in an answer")


def settings(trial, scene):
    """A stored setting is proven by what the group's next plain message does, against file and environment."""
    from peer import Peer
    from backend_lifecycle import wait

    host = scene.host
    host.env["CLI_CHAT_QQ"] = key()
    # The environment turns it off everywhere; what chat stores stands above that.
    host.env["CONVERSATION_AUTO_REPLY_ENABLED"] = "false"
    host.config.write_text(host.base + f"""
[qq]
namespace="compact"
designated_ingress="100"
[qq.groups]
"700"="open"
"701"="open"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="CLI_CHAT_QQ"
""")
    admin, name = "/ai admin config ", "conversation.auto_reply_enabled"
    count = iter(range(7001, 8000))

    def ask(text, **kw):
        return scene.answer(scene.send(admin + text, **kw)["event"])

    def number(answer):
        return int(answer.split("变更编号：")[1].split("。")[0])

    def overrides():
        return scene.rows("SELECT key,scope,scope_id,value FROM config_overrides ORDER BY 1,2,3")

    def proved(*names, **detail):
        for item in names:
            trial.observe(admin + item, "Rust ingress", **detail)

    def connect():
        return closing(Peer(f"127.0.0.1:{host.port}", "100", host.env["CLI_CHAT_QQ"]))

    def accepted(peer, group):
        mid = next(count)
        peer.send(dict(self_id=100, post_type="message", message_type="group", group_id=group, user_id=201,
                       message_id=mid, time=1700000000 + mid, sender={"nickname": "Bob", "card": "Bob"},
                       message=[dict(type="text", data={"text": f"fixture remark {mid}"})]))
        event, = wait(lambda: scene.rows("SELECT event_id FROM event_locators WHERE native_id=?", str(mid)),
                      "message not recorded")
        return bool(scene.rows("SELECT 1 FROM accepted_sources WHERE event_id=?", *event))

    space = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
    limit = "rate_limit.per_user_per_minute"
    with host.running(), connect() as peer:
        wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
        with trial.run("config reads"):
            check(name in ask("list conversation"), "setting not listed")
            check(name in ask("search 自动") or name in ask("search auto_reply"), "setting not found")
            check(name + " = " in ask("get " + name) and "来源：env" in ask("get " + name), "wrong setting")
            check("只限超级管理员" in ask(f"set {name} true") and not overrides(), "member changed a setting")
            proved("list", "search", "get", member_read=True)
        host.op("person", "set-admin", scene.actor, "true")
        with trial.run("config precedence"):
            check(not accepted(peer, 700) and not accepted(peer, 701), "environment ignored")
            source = key()
            first = ask(f"set {name} true", source=source)
            check("已立即生效" in first and accepted(peer, 700) and accepted(peer, 701), "stored value not in force")
            check(ask(f"set {name} true", source=source) == first
                  and scene.rows("SELECT count(*) FROM chat_changes") == [(1,)], "a repeated message changed it twice")
            narrow = ask(f"set {name} false group current", group=space)
            check(not accepted(peer, 700) and accepted(peer, 701), "group value not in force in its group alone")
            check("来源：runtime:global" in ask("get " + name), "wrong source")
            proved("set", scopes=["global", "group"], environment="overridden")
            check("（" in ask("history " + name), "scope missing from history")
            proved("history")
            ask(f"rollback {number(narrow)}")
            check(accepted(peer, 700), "rollback not in force")
            proved("rollback")
            check("已有其他修改" in ask(f"rollback {number(narrow)}"), "a later change was overwritten")
            ask("unset " + name)
            check(not accepted(peer, 700) and not accepted(peer, 701) and not overrides(), "environment not back in force")
            proved("unset", environment="in force")
        with trial.run("config undo"):
            ask(f"set {name} true")
            check(accepted(peer, 701), "stored value not in force")
            asked, source = "/ai admin undo", key()
            back = scene.answer(scene.send(asked, source=source)["event"])
            check("变更编号" in back and not accepted(peer, 701), "setting not undone")
            changes = scene.rows("SELECT count(*) FROM chat_changes")
            check(scene.answer(scene.send(asked, source=source)["event"]) == back
                  and scene.rows("SELECT count(*) FROM chat_changes") == changes, "undone twice")
            trial.observe("/ai admin undo", "Rust ingress", undone="config set")
        with trial.run("config refusals"):
            before = overrides()
            for text, why in (("asr.api_key x", "密钥"), ("app.port 1", "app.port"),
                              ("context.local_event_limit 5", "不起作用"), (name + " perhaps", name)):
                answer = ask("set " + text)
                check("已处理" not in answer and why in answer, "a protected or useless setting was accepted")
            text = host.config.read_text()
            host.config.write_text(text + "\nkey = fixture-canary\n")
            answer = ask("set reply.hard_max_messages 3")
            host.config.write_text(text)
            check("see line" in answer and "fixture-canary" not in answer, "the file was quoted")
            check(overrides() == before, "refused setting stored")
        with trial.run("config restart"):
            old = ask("get " + limit)
            check("需要重启" in ask(f"set {limit} 37"), "restart not announced")
            check(ask("get " + limit) == old, "a restart setting changed at once")
    # Remove the fixture override so the persisted rate limit is observable.
    host.env.pop("PER_USER_REQUESTS_PER_MINUTE")
    with host.running():
        with trial.run("config after restart"):
            check(f"{limit} = 37" in ask("get " + limit), "restart setting not loaded")
        with trial.run("config after a forget"):
            host.op("person", "set-admin", scene.other, "true")
            mine = number(ask(f"set {name} true"))
            ask(f"set {name} false", other=True)
            now = overrides()
            host.op("privacy", "forget", "w17-config-forget", scene.other)
            check(not scene.rows("SELECT 1 FROM chat_changes WHERE actor=?", scene.other), "the change names its author")
            check("已有其他修改" in ask(f"rollback {mine}") and overrides() == now,
                  "a forgotten person's change was overwritten")


@contextmanager
def fixture_manager(path):
    """A stand-in for the environment Manager: one JSON line in, one out, every request kept."""
    import socketserver
    import threading
    asked, state = [], dict(snapshots=[dict(id="fixture-ready", state="ready"), dict(id="fixture-half", state="creating")],
                            last_restore=None)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline()
            if not line:
                return
            frame = json.loads(line)
            method = frame["method"]
            if not method.startswith("environment_"):
                answer = dict(error="fixture_method")
            elif method == "environment_status":
                answer = dict(ready=True, active_runs=["one"], limits=dict(cpus=2, memory_mib=512), **state)
            else:
                asked.append((method, frame["args"], frame["request_id"]))
                if method == "environment_snapshot":
                    made = dict(id="fixture-new", state="creating")
                    state["snapshots"].append(made)
                    answer = dict(snapshot=made)
                else:
                    state["last_restore"] = dict(snapshot_id=frame["args"]["snapshot_id"], state="restoring")
                    answer = dict(restore=state["last_restore"])
            self.wfile.write(json.dumps(answer).encode() + b"\n")

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    with Server(str(path), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield asked
        finally:
            server.shutdown()
            thread.join()


def operations(trial, scene):
    host, admin = scene.host, "/ai admin "

    def ask(text, **kw):
        return scene.answer(scene.send(admin + text, **kw)["event"])

    def proved(name, **detail):
        trial.observe(admin + name, "Rust ingress", **detail)

    with host.running():
        host.op("person", "set-admin", scene.actor, "true")
        with trial.run("environment missing"):
            check("没有配置" in ask("environment"), "invented an environment")
        runs = []
        for _ in range(2):
            first = scene.send("/ai ping")["event"]
            scene.answer(first)
            runs += scene.rows("""SELECT x.id,e.entry_id FROM executions x JOIN events e ON e.id=x.source
                                  WHERE e.id=?""", first)
        execution, entry = runs[0]
    with closing(sqlite3.connect(host.data / "core.sqlite")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        task = db.execute("INSERT INTO schedules(owner,creator_execution,entry,status,next_due) VALUES(?,?,?,'paused',NULL)",
                          (scene.actor, execution, entry)).lastrowid
        db.execute("INSERT INTO schedule_versions VALUES(?,1,?,?,?,'UTC')",
                   (task, FIXTURE + "private title", FIXTURE + "private body", '{"type":"after","seconds":7200}'))
        for (run, _), age, diagnostic in zip(runs, (60, 90000), ("fixture_recent", "fixture_yesterday")):
            db.execute("""INSERT INTO schedule_occurrences(schedule,version,planned_utc,execution,owner,entry,status,profile,
                          diagnostic) VALUES(?,1,(unixepoch()-?)*1000,?,?,?,'failed','{}',?)""",
                       (task, age, run, scene.actor, entry, diagnostic))
        db.commit()

    with tempfile.TemporaryDirectory(prefix="w17-") as short:
        path = Path(short) / "m.sock"
        host.env["YUKI_ENV_MANAGER_SOCKET"] = str(path)
        with fixture_manager(path) as asked, host.running():
            with trial.run("logs"):
                check("只限超级管理员" in ask("logs", other=True), "member read the errors")
                day = ask("logs")
                check(f"定时任务 #{task} fixture_recent" in day and "fixture_yesterday" not in day, "wrong day")
                check("private" not in day, "content in the errors")
                check("fixture_yesterday" in ask("logs 48"), "wrong hours")
                check("没有错误记录。" in ask("logs 24 2") and "用法" in ask("logs soon"), "wrong page")
                proved("logs", failures=1)
            with trial.run("manual"):
                directory = ask("manual", other=True)
                check("【功能】" in directory and "manual <页名>" in directory, "wrong directory")
                page = ask("manual skills", other=True)
                check(page.startswith("skills：") and len(page) > 300, "wrong page")
                check("手册里没有" in ask("manual no-such-page"), "invented page")
                check("manual skills" in ask("search 怎么教你一个技能"), "page not found by its subject")
                proved("manual", page="skills")
            with trial.run("environment"):
                shown = ask("environment", other=True)
                check("环境可用，运行中 1 条命令。限额 CPU 2，内存 512 MiB。" in shown and "上次还原 无" in shown, "wrong state")
                proved("environment", member_read=True)
                check(ask("environment snapshots").splitlines() == ["fixture-ready · ready", "fixture-half · creating"],
                      "wrong snapshots")
                proved("environment snapshots", listed=2)
                check("只限超级管理员" in ask("environment snapshot stolen", other=True) and not asked, "member took one")
                source = key()
                answer = ask("environment snapshot fixture note", source=source)
                check("快照 fixture-new · creating" in answer, "snapshot not submitted")
                check(ask("environment snapshot fixture note", source=source) == answer and len(asked) == 1,
                      "a repeated message took a second snapshot")
                check(asked[0][1] == dict(actor=dict(person_id=scene.actor), note="fixture note"), "wrong request")
                proved("environment snapshot", requests=1)
                for wanted in ("missing", "fixture-half"):
                    check("没有找到这份可还原的快照" in ask("environment restore " + wanted), "restored an unready snapshot")
                number = scene.send(admin + "environment restore fixture-ready")["event"]
                check("快照之后的文件改动会丢" in scene.answer(number) and len(asked) == 1, "restored before confirmation")
                check("没有等你确认" in scene.answer(scene.send(f"确认 {number}", other=True)["event"]), "another confirmed")
                check("还原 fixture-ready · restoring" in scene.answer(scene.send(f"确认 {number}")["event"]),
                      "restore not submitted")
                check([a[0] for a in asked] == ["environment_snapshot", "environment_restore"], "wrong requests")
                proved("environment restore", confirmed=number)
                check("fixture-ready restoring" in ask("environment"), "restore not shown")
                number = scene.send(admin + "environment restore fixture-ready")["event"]
                scene.answer(number)
                host.op("person", "set-admin", scene.actor, "false")
                check("restoring" not in scene.answer(scene.send(f"确认 {number}")["event"]) and len(asked) == 2,
                      "restored for somebody who is no administrator any more")
                host.op("person", "set-admin", scene.actor, "true")


# Speaks the plugin protocol over stdio with the standard library alone, and publishes one notice when told to.
_NEWS = """
import json, os, sys, threading, time
from pathlib import Path
folder = Path(sys.argv[1])
binding = json.loads(os.environ["YUKI_PLUGIN_BINDING"])
version = dict(major=1, minor=0)
lock = threading.Lock()
def send(**frame):
    with lock:
        print(json.dumps(dict(jsonrpc="2.0", **frame)), flush=True)
send(id=1, method="initialize", params=dict(versions=dict(min=version, max=version), required_features=["initialize"],
     manifest_revision=binding["manifest_revision"], declarations=binding["declarations"]))
json.loads(sys.stdin.buffer.readline())["result"]
def publish():
    while not (folder / "publish.json").exists():
        time.sleep(.05)
    send(id=2, method="notification.publish", params=json.loads((folder / "publish.json").read_text()))
threading.Thread(target=publish, daemon=True).start()
for line in sys.stdin.buffer:
    frame = json.loads(line)
    if frame.get("method") == "plugin.observe":
        send(id=frame["id"], result=dict(fixture="observed"))
    elif frame.get("id") == 2:
        (folder / "published.new").write_text(json.dumps(frame))
        (folder / "published.new").replace(folder / "published.json")
"""


# The sticker collection's private tool as the Host asks it, on two collections counted in a file.
_STICKERS = """
import json, os, sys
from pathlib import Path
folder = Path(sys.argv[1])
binding = json.loads(os.environ["YUKI_PLUGIN_BINDING"])
version = dict(major=1, minor=0)
def send(**frame):
    print(json.dumps(dict(jsonrpc="2.0", **frame)), flush=True)
send(id=1, method="initialize", params=dict(versions=dict(min=version, max=version), required_features=["initialize"],
     manifest_revision=binding["manifest_revision"], declarations=binding["declarations"]))
json.loads(sys.stdin.buffer.readline())["result"]
ready = dict(qq=False, telegram=False)
for line in sys.stdin.buffer:
    frame = json.loads(line)
    if frame.get("method") != "tool.call":
        continue
    asked = frame["params"]["arguments"]
    with (folder / "asked.jsonl").open("a") as log:
        log.write(json.dumps(asked) + chr(10))
    if asked["action"] == "rebuild":
        chosen = [asked["platform"]] if "platform" in asked else list(ready)
        ready.update(dict.fromkeys(chosen, True))
        data = dict(files=3 * len(chosen), assets=2 * len(chosen), errors=0)
    else:
        data = dict(platforms=[dict(platform=p, count=2, ready=r) for p, r in ready.items()])
    send(id=frame["id"], result=dict(ok=True, data=data))
"""


def stickers(trial, scene):
    """`sticker` asks the plugin that keeps the collections, and says so when there is none."""
    host, admin = scene.host, "/ai admin sticker"
    host.env["PLUGIN_SYSTEM_ENABLED"] = "true"  # Off by default, as upstream (config.py:251).

    def ask(text="", **kw):
        return scene.answer(scene.send((admin + " " + text).strip(), **kw)["event"])

    with host.running():
        host.op("person", "set-admin", scene.actor, "true")
        with trial.run("sticker missing"):
            check(ask() == "表情库暂时不可用，请检查运行环境。", "invented a collection")
            check(ask("rebuild") == "表情索引重建失败，请检查运行环境。", "claimed a rebuild without a collection")
    folder = host.work / "stickers"
    folder.mkdir()
    host.config.write_text(host.base + f"""
[[plugins]]
id="fixture.stickers"
namespace="fixture.stickers"
program={json.dumps(sys.executable)}
args={json.dumps(["-I", "-B", "-c", _STICKERS, str(folder)])}
grants=["tool.call","forget.owner"]
[[plugins.tools]]
name="sticker_catalog"
description="Fixture collection."
parallel_read=false
cacheable=false
schema={{type="object"}}
""")
    with host.running(), trial.run("sticker"):
        from backend_lifecycle import wait
        wait(lambda: scene.rows("SELECT 1 FROM host_installations WHERE plugin='fixture.stickers' AND online"),
             "sticker plugin offline")
        before = "qq · 2 个表情 · 索引未建立\ntelegram · 2 个表情 · 索引未建立"
        check(ask() == before, "wrong collections")
        trial.observe(admin, "Rust ingress")
        check("只限超级管理员" in ask("rebuild qq", other=True), "member rebuilt the index")
        check(ask() == before, "a refused rebuild changed an index")
        source = key()
        done = "表情索引重建：3 个文件，2 个表情，0 个错误。"
        check(ask("rebuild qq", source=source) == done, "wrong rebuild")
        check(ask("rebuild qq", source=source) == done, "a repeated message was answered differently")
        check(ask() == before.replace("未建立", "已建立", 1), "the chosen platform was not rebuilt alone")
        check(ask("rebuild") == "表情索引重建：6 个文件，4 个表情，0 个错误。", "wrong rebuild of every platform")
        asked = [json.loads(line) for line in (folder / "asked.jsonl").read_text().splitlines()]
        check([a for a in asked if a["action"] == "rebuild"] ==
              [dict(action="rebuild", platform="qq"), dict(action="rebuild")], "a rebuild was refused or repeated wrongly")
        trial.observe(admin + " rebuild", "Rust ingress", requests=2)


def plugins(trial, scene):
    """The commands on an installed fixture plugin: its process, its approval, its settings, its undelivered notice."""
    from peer import Peer
    from backend_lifecycle import wait

    host, actor = scene.host, scene.actor
    host.env.update(CLI_CHAT_QQ=key(), PLUGIN_SYSTEM_ENABLED="true")  # Off by default, as upstream (config.py:251).
    with host.running():
        host.op("person", "set-admin", actor, "true")
        first = scene.send("/ai ping")["event"]
        scene.answer(first)
        entry, = scene.rows("SELECT entry_id FROM events WHERE id=?", first)[0]
    folder = host.work / "news"
    folder.mkdir()
    base = host.base + f"""
[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="CLI_CHAT_QQ"
"""
    host.config.write_text(base)
    admin, name = "/ai admin plugin ", "fixture.news"

    def notice():
        return scene.rows("""SELECT c.id,d.state,c.error_category FROM notification_outbox_control c
                             JOIN notification_deliveries d USING(publication,ordinal)""")

    def connect():
        peer = Peer(f"127.0.0.1:{host.port}", "100", host.env["CLI_CHAT_QQ"])
        wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
        return closing(peer)

    with host.running():
        with connect() as peer:
            chat = Chat(trial, scene, peer)

            def status():
                return chat.data(admin + "show " + name)["status"]
            with trial.run("plugin discovery"):
                check(name not in chat.ask(admin + "list"), "plugin before its declaration")
                host.config.write_text(base + f"""
[[plugins]]
id="{name}"
namespace="{name}"
program={json.dumps(sys.executable)}
args={json.dumps(["-I", "-B", "-c", _NEWS, str(folder)])}
grants=["plugin.config.read","plugin.observe","notification.publish","forget.owner"]
[plugins.configuration]
secret_fields=[]
[plugins.configuration.schema]
type="object"
additionalProperties=false
[plugins.configuration.schema.properties.label]
type="string"
default="unset"
[plugins.notifications]
agent=false
[plugins.notifications.targets]
{json.dumps(entry)}={json.dumps(scene.bot)}
""")
                check("只限超级管理员" in chat.ask(admin + "discover", 201), "member scanned the plugins")
                chat.data(admin + "discover")
                check(status() == "discovered", "plugin not found")
                chat.proved(admin + "discover", admin + "show")
                check(name in json.dumps(chat.data(admin + "list")), "plugin not listed")
                chat.proved(admin + "list", admin.strip())
            with trial.run("plugin approval"):
                asked = "plugin.config.read plugin.observe notification.publish forget.owner"
                check("只限超级管理员" in chat.ask(admin + f"approve {name} {asked}", 201), "member approved")
                chat.data(admin + f"approve {name} {asked}")
                check(set(chat.data(admin + "show " + name)["approved_permissions"]) == set(asked.split()), "not approved")
                chat.proved(admin + "approve")
            with trial.run("plugin configuration"):
                check(chat.data(admin + "configuration " + name)["values"] == {"label": "unset"}, "wrong settings")
                chat.proved(admin + "configuration")
                check("JSON 对象" in chat.ask(admin + f"configure {name} plain"), "text accepted as settings")
                chat.data(admin + f"configure {name} " + json.dumps(dict(label="fixture")))
                check(chat.data(admin + "configuration " + name)["values"] == {"label": "fixture"}, "settings unchanged")
                chat.proved(admin + "configure")
            with trial.run("plugin process"):
                chat.data(admin + "enable " + name)
                check(status() == "running", "plugin not started")
                chat.proved(admin + "enable")
                check(chat.data(admin + "observe " + name) == {"fixture": "observed"}, "wrong observation")
                chat.proved(admin + "observe")
        with trial.run("plugin offline"):
            import time
            wait(lambda: not host.op("qq", "status", "100")["online"], "OneBot still online")
            body = dict(event_key=key(), event_type="fixture", external_source="w17",
                        target=dict(target_type="private", target_id=actor, conversation_id=entry),
                        occurred_at="2026-11-05T00:00:00Z", summary="fixture", text=FIXTURE + "notice")
            (folder / "publish.new").write_text(json.dumps(body))
            (folder / "publish.new").rename(folder / "publish.json")
            wait((folder / "published.json").is_file, "publisher did not receive a receipt")
            receipt = json.loads((folder / "published.json").read_bytes())["result"]
            check(receipt["event_created"] and receipt["delivery_enqueued"], "notification not queued")
            publication = receipt["notification_id"]
            # Do not have the restarted plugin publish the same fixture a second time.
            (folder / "publish.json").rename(folder / "consumed.json")
            time.sleep(1.5)  # Give the transport at least one offline pass.
            (number, state, reason), = notice()
            check((state, reason) == ("pending", None), "offline delivery should wait without an error")
            (execution, operation, attempts, effect, plans), = scene.rows("""
                SELECT d.execution,d.operation,c.attempts,o.state,
                       (SELECT count(*) FROM social_plans s WHERE s.namespace=d.execution AND s.operation_id=d.operation)
                FROM notification_deliveries d JOIN notification_outbox_control c USING(publication,ordinal)
                JOIN operations o ON o.namespace=d.execution AND o.operation_id=d.operation
                WHERE d.publication=?""", publication)
            check((attempts, effect, plans) == (0, "intent", 0), "offline notification dispatched")

    with trial.run("plugin outbox"):
        check("plugin offline" not in trial.failures, "offline notification fixture unavailable")
        # Seed the stopped fixture as tests/harness/control_outbox.py::left_failed does.
        # An older Host could leave an untouched delivery failed. Current offline sends stay pending.
        with closing(sqlite3.connect(host.data / "core.sqlite")) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            for sql, value in (
                ("UPDATE notification_deliveries SET state='failed' WHERE publication=? AND state='pending'", publication),
                ("UPDATE notification_outbox_control SET attempts=1,error_category='bot_unavailable' WHERE id=? AND attempts=0", number),
                ("UPDATE executions SET state='held' WHERE id=? AND state='running'", execution),
            ):
                check(db.execute(sql, (value,)).rowcount == 1, "legacy outbox fixture precondition failed")
        with host.running(), connect() as peer:
            chat = Chat(trial, scene, peer)
            chat.number += 200
            item, = chat.data(admin + "outbox " + name)["items"]
            check((item["id"], item["status"], item["last_error_category"]) == (number, "failed", "bot_unavailable"),
                  "wrong notice")
            check(chat.data(admin + f"outbox {name} {number}")["items"] == [], "cursor ignored")
            check("数字" in chat.ask(admin + f"outbox {name} soon"), "wrong cursor accepted")
            chat.proved(admin + "outbox", private_text=False, fixture="legacy predispatch failure")
            check("只限超级管理员" in chat.ask(admin + f"retry {number}", 201), "member retried")
            check(notice() == [(number, "failed", "bot_unavailable")], "member changed the failed notification")
            chat.data(admin + f"retry {number}")
            check(notice() == [(number, "pending", "manual_retry")], "original notification not requeued")
            # The first manual retry has a ten-second delay. Acknowledge only the original physical send.
            check(not peer.idle(15), "no notification after retry delay")
            wire = peer.receive()
            check(wire["action"] == "send_private_msg" and str(wire["params"]["user_id"]) == "200"
                  and wire["params"]["message"] == [dict(type="text", data=dict(text=body["text"]))]
                  and scene.rows("SELECT 'social:'||child FROM social_parts WHERE namespace=? AND operation_id=?",
                                 execution, operation) == [(wire["echo"],)], "retry replaced the original send")
            peer.send(dict(echo=wire["echo"], status="ok", retcode=0, data=dict(message_id=37001)))
            wait(lambda: notice() == [(number, "confirmed", None)], "retry not confirmed")
            check(chat.data(admin + "outbox " + name)["items"] == [], "confirmed notice still in outbox")
            chat.proved(admin + "retry", notice=number, fixture="legacy predispatch failure", confirmed=True)
    with host.running():
        with trial.run("plugin stop"), connect() as peer:
            chat = Chat(trial, scene, peer)
            chat.number += 400
            chat.data(admin + "disable " + name)
            check(chat.data(admin + "show " + name)["status"] == "disabled", "plugin still enabled")
            chat.proved(admin + "disable")


def work(trial, scene):
    """Work held in its waits, delegations on a stand-in connector, and the model's own management calls."""
    from backend_personal_checks import result, scripted, tool
    from backend_lifecycle import wait

    host, actor, other, admin = scene.host, scene.actor, scene.other, "/ai admin "
    with host.running():
        host.op("person", "set-admin", actor, "true")
        device = host.pair(actor, "connector")
    instance = key()
    with closing(sqlite3.connect(host.data / "core.sqlite")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("INSERT INTO agent_instances(id,device,local_id,catalog,epoch) VALUES(?,?,'fixture',?,1)",
                   (instance, device["device_id"], json.dumps(dict(label="fixture agent", driver="codex"))))
        db.commit()

    def ask(text, **kw):
        return scene.answer(scene.send(admin + text, **kw)["event"])

    def proved(name, **detail):
        trial.observe(admin + name, "Rust ingress", **detail)

    def state(identity):
        return scene.rows("SELECT status FROM work_nodes WHERE id=?", identity)[0][0]

    host.env["PLUGIN_SYSTEM_ENABLED"] = "true"  # scripted() waits for its connector to connect.
    with scripted(host) as (driver, marker, connector):
        def turn(**kw):
            """A turn of its own: requests that earlier turns left behind are let go."""
            text = f"{marker} {key()}"
            scene.send(text, **kw)
            for _ in range(12):
                if text in json.dumps(driver.next()["messages"]):
                    return
            raise AssertionError("no request for the message")

        def step(identity, *calls):
            """These calls, and what the call of that name answered in the request that follows."""
            request = driver.next(*calls)
            for _ in range(12):
                if any(m.get("tool_call_id") == identity for m in request["messages"]):
                    return result(request, identity)
                request = driver.next()
            raise AssertionError("no request with the result")

        def started(name, **kw):
            turn(**kw)
            return step(name, tool("manage_task", name, action="start", goal=FIXTURE + name))["work_id"]

        with trial.run("work commands"):
            one = started("held")
            driver.release(tool("wait", "held-wait", **{"for": [dict(message=True)]}))
            wait(lambda: state(one) == "need_input", "Work not waiting")
            check(one in ask("work list") and one in ask("work") and one not in ask("work list", other=True), "wrong list")
            check(one in ask("work list waiting_user") and one not in ask("work list completed"), "state ignored")
            check("没有“lost”这个状态" in ask("work list lost"), "unknown state accepted")
            proved("work list", waiting=1)
            proved("work", waiting=1)
            check(json.loads(ask("work show " + one))["id"] == one, "wrong Work")
            check(one not in ask("work show " + one, other=True), "foreign Work disclosed")
            proved("work show", foreign_refused=True)
            check("只限超级管理员" in ask("work cancel " + one, other=True) and state(one) == "need_input", "member cancelled")
            json.loads(ask("work resume " + one))
            check(marker in json.dumps(driver.next()["messages"]), "Work not resumed")
            proved("work resume", continued=True)
            json.loads(ask("work cancel " + one))
            check(state(one) == "cancelled", "Work not cancelled")
            check("precondition_failed" in ask("work cancel " + one), "cancelled twice")
            proved("work cancel", state="cancelled")
            driver.release()

        with trial.run("stop open work"):
            foreign = started("foreign", other=True)
            driver.release(tool("wait", "foreign-wait", **{"for": [dict(message=True)]}))
            wait(lambda: state(foreign) == "need_input", "Work not waiting")
            top = started("parent")
            child = step("child", tool("start_subtask", "child", goal=marker + " child"))["child_id"]
            driver.release(tool("wait", "parent-wait", **{"for": [dict(run=child)]}))
            wait(lambda: scene.rows("SELECT 1 FROM work_waits WHERE work=? AND state='armed'", top), "wait not armed")
            check(scene.answer(scene.send("/ai stop")["event"]) == "已取消当前 AI 请求。", "nothing stopped")
            check((state(top), state(child), state(foreign)) == ("cancelled", "cancelled", "need_input"), "wrong Work stopped")
            check(not scene.rows("SELECT 1 FROM work_waits WHERE work IN(?,?) AND state='armed'", top, child), "wait kept")
            check(scene.answer(scene.send("/ai stop")["event"]) == "当前没有正在处理的 AI 请求。", "stopped twice")
            driver.release()

        proof = host.http("/core/v1/entry/exchange", device["token"], dict(purpose="connector", plugin="connector"))["proof"]
        check(connector.call("device.connect", proof=proof)["device_id"] == device["device_id"], "wrong device")
        there = dict(device=device["device_id"], agent=instance)

        def delegated(name, **kw):
            started(name, **kw)
            call = tool("start_subtask", name + "-run", goal=FIXTURE + "question", executor=there)
            record = step(name + "-run", call)["child_id"]
            connector.take(record, "prompt")
            return record

        with trial.run("agents directory"):
            turn()
            found = step("agents", tool("get_tasks", "agents", agents={}))
            check([d["id"] for d in found["devices"]] == [device["device_id"]]
                  and [i["id"] for i in found["instances"]] == [instance] and found["shared"] == [], "wrong directory")
            driver.release()

        with trial.run("delegation commands"):
            record = delegated("own")
            check(record in ask("delegation list") and record in ask("delegation"), "delegation not listed")
            check(record not in ask("delegation list", other=True), "foreign delegation disclosed")
            proved("delegation list", running=1)
            proved("delegation", running=1)
            check("not_found" in ask("delegation stop " + record, other=True), "foreign delegation stopped")
            json.loads(ask("delegation stop " + record))
            connector.take(record, "cancel")
            check(state(record) == "cancelled", "delegation still open")
            proved("delegation stop", device_told=True)
            driver.release()

        with trial.run("share stop"):
            grant = json.loads(ask(f"share grant {instance} {other} fixture agent"))["id"]
            record = delegated("shared", other=True)
            check(scene.rows("SELECT grant_id FROM agent_share_runs WHERE work=?", record) == [(grant,)], "not a shared run")
            check(json.loads(ask("share stop " + grant))["stopped"], "nothing stopped")
            connector.take(record, "cancel")
            check(state(record) == "cancelled", "shared run still open")
            proved("share stop", device_told=True)
            driver.release()

        def managed(name, command, **kw):
            turn(**kw)
            answer = step(name, tool("yuki", name, command=command))
            driver.release()
            return answer

        def overrides():
            return scene.rows("SELECT key,value FROM config_overrides")

        with trial.run("the model's management calls"):
            wanted = "config set reply.hard_max_messages 9"
            check(managed("member-set", wanted, other=True)["error"] == "superuser_required" and not overrides(),
                  "a member's turn changed a setting")
            changed = managed("admin-set", wanted)
            check(changed["ok"] is True and len(overrides()) == 1, "the administrator's turn changed nothing")
            check(managed("admin-undo", "undo")["ok"] is True and not overrides(), "change not undone")
            view = managed("admin-grant", "person grant " + other)
            check(view["status"] == "confirmation_required"
                  and scene.rows("SELECT admin FROM persons WHERE id=?", other) == [(0,)], "granted without the person")
            confirmed = "确认 " + str(view["confirm"])
            check("没有等你确认" in scene.answer(scene.send(confirmed, other=True)["event"]), "another person confirmed")
            check(scene.answer(scene.send(confirmed)["event"]).startswith("已执行 person grant。")
                  and scene.rows("SELECT admin FROM persons WHERE id=?", other) == [(1,)], "confirmation had no effect")


def groups(trial, scene):
    from peer import Peer
    from backend_lifecycle import wait

    host = scene.host
    host.env["CLI_CHAT_QQ"] = key()
    host.config.write_text(host.base + f"""
[qq]
namespace="compact"
designated_ingress="100"
[qq.groups]
"700"="open"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="CLI_CHAT_QQ"
""")
    paths = {
        "/ai admin group current disable": "/ai admin group <current|Space ID> disable",
        "/ai admin group current enable": "/ai admin group <current|Space ID> enable",
    }
    with host.running(), closing(Peer(f"127.0.0.1:{host.port}", "100", host.env["CLI_CHAT_QQ"])) as peer:
        wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
        host.op("person", "set-admin", scene.actor, "true")
        where = '["qq","compact","700"]'
        off = f"已停用群 {where}：启用 → 停用，已立即生效。撤回：/ai admin group {where} enable"
        commands = [("/ai admin group current disable", 201, "操作未完成：“group disable”只限超级管理员。"),
                    ("/ai off", 200, off),
                    ("/ai on", 200, "已启用当前群并恢复可用路由；会话和记忆保持不变。"),
                    ("/ai admin group current disable", 200, off),
                    ("/ai admin group current enable", 200, "已启用当前群并恢复可用路由；会话和记忆保持不变。")]
        for mid, (command, user, expected) in enumerate(commands, 7001):
            peer.send(dict(self_id=100, post_type="message", message_type="group", group_id=700, user_id=user,
                           message_id=mid, time=1700000000 + mid, sender={"nickname": "Alice", "card": "Alice"},
                           message=[dict(type="text", data={"text": command})]))
            probed = False
            for _ in range(12):
                frame = peer.receive()
                check(frame is not None, "OneBot unavailable")
                action = frame["action"]
                data = {}
                if action == "get_group_member_info":
                    data = dict(user_id=100, group_id=700)
                    probed = True
                elif action == "send_group_msg":
                    check(str(frame["params"]["group_id"]) == "700" and frame["params"]["message"] == expected,
                          "wrong group response")
                    data = {"message_id": 9000 + mid}
                peer.send(dict(echo=frame["echo"], status="ok", retcode=0, data=data))
                if action == "send_group_msg":
                    break
            else:
                raise AssertionError("missing group response")
            state = scene.rows("SELECT stage,enabled FROM recovered_groups WHERE namespace='compact' AND native_group='700'")
            enabled = expected.startswith("已启用")
            check(state == ([] if user == 201 else [(None, int(enabled))]), "wrong group state")
            check(not enabled or probed, "missing membership check")
            trial.observe(paths.get(command, command), "Rust OneBot loopback", input=command, reply=expected,
                          switch=state, membership_check=probed)


# The extension's Manager on its own store, as the setup starts it but without a container.
_MANAGER = """
import asyncio, sys
from pathlib import Path
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

async def main(folder, socket):
    (folder / "home").mkdir()
    manager = PersistentManager(folder / "manager", WorkspaceStore(folder / "artifacts"), "image", "egress", "",
                                folder / "home", testing=True)
    manager.files.root.mkdir(parents=True, exist_ok=True)
    manager.ready, manager.container_id = True, "fixture"
    async with await asyncio.start_unix_server(manager.serve, socket):
        print(manager.files.root, flush=True)
        await asyncio.Event().wait()

asyncio.run(main(Path(sys.argv[1]), sys.argv[2]))
"""


def png(red, green, blue):
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack("!I", len(body)) + kind + body + struct.pack("!I", zlib.crc32(kind + body))
    rows = (b"\0" + bytes((red, green, blue)) * 8) * 8
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class Room:
    """A OneBot gateway that gives its pictures, confirms what is sent, and keeps both."""

    def __init__(self, port, token):
        import threading
        from peer import Peer
        self.peer, self.pictures, self.fetched, self.sent = Peer(f"127.0.0.1:{port}", "100", token), {}, [], []
        self.number = 4000
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        import base64
        try:
            while (frame := self.peer.receive()) is not None:
                action, params, data = frame["action"], frame["params"], {}
                if action == "get_image":
                    self.fetched.append(params["file"])
                    data = dict(base64=base64.b64encode(self.pictures[params["file"]]).decode())
                elif action.startswith("send_"):
                    self.sent.append(params["message"])
                    data = dict(message_id=90000 + len(self.sent))
                self.peer.send(dict(echo=frame["echo"], status="ok", retcode=0, data=data))
        except (OSError, ValueError):
            pass  # closed below, while it was reading

    def say(self, *segments):
        self.number += 1
        self.peer.send(dict(self_id=100, post_type="message", message_type="private", user_id=200, sub_type="friend",
                            message_id=self.number, time=1700000000 + self.number, sender={"nickname": "Alice"},
                            message=list(segments)))
        return str(self.number)

    def close(self):
        import socket
        self.peer.socket.shutdown(socket.SHUT_RDWR)
        self.thread.join(timeout=5)
        self.peer.close()


@contextmanager
def seeing_model():
    """A chat model that sees. The scene answers each turn; a request to describe a sticker is kept and refused."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import queue
    import threading
    turns, described = queue.Queue(), []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "为共享表情图片建立检索资料" in json.dumps(body, ensure_ascii=False):
                described.append(body)
                return self.send_error(400)
            answer = queue.Queue()
            turns.put((body, answer))
            calls = answer.get(timeout=60)
            message = dict(role="assistant", content=None if calls else "好")
            if calls:
                message["tool_calls"] = calls
            raw = json.dumps(dict(choices=[dict(message=message, finish_reason="tool_calls" if calls else "stop")],
                                  usage=dict(prompt_tokens=9, completion_tokens=3))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", turns, described
        finally:
            server.shutdown()
            thread.join()


def collection(trial, scene, ext):
    """Yuki's stickers with both repositories' own code: the Host, the extension's sticker plugin, its Manager and the
    index tool her terminal has. The gateway and the model are stand-ins."""
    import tomllib
    from backend_lifecycle import wait
    from backend_personal_checks import result, tool

    host, python = scene.host, ext / "plugins/env/python"
    libs = host.work / "libs"
    # The locked packages the extension's own case of this plugin uses, by their digests. This container has no network:
    # who starts it puts the wheels there.
    subprocess.run([sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "install", "--no-deps",
                    "--require-hashes", "--only-binary=:all:", "--no-compile", "--no-cache-dir", "--target", str(libs),
                    "--no-index", "--find-links", os.environ["YUKI_WHEELS"],
                    "-r", str(ext / "plugins/client/python/requirements-linux-amd64.txt"),
                    "-r", str(ext / "plugins/media/inspection-requirements.txt")],
                   check=True, capture_output=True, timeout=300)
    wheel, = (ext / "compat/stable-1.4").glob("yuki_plugin_sdk-*.whl")
    with zipfile.ZipFile(wheel) as packed:
        packed.extractall(libs)
    paths = [str(python / "src"), str(libs)]
    plugins = tomllib.loads((python / "deploy/yuki-plugins.toml").read_text())["plugins"]

    def bridge(identity, module):
        spec, = [row for row in plugins if row["id"] == identity]
        check(spec["args"] == ["-P", "-m", module], "the image starts another plugin")
        start = f"import sys; sys.path[:0]={paths!r}; from {module} import main; main()"
        args = ["-I", "-B", "-c", start]
        spec.update(program=sys.executable, args=args, erasure_args=args)
        tools = spec.pop("tools")
        lines = ["[[plugins]]", *(f"{k}={json.dumps(v)}" for k, v in spec.items())]
        for declared in tools:
            check(declared.pop("schema") == {"type": "object"}, "unexpected tool schema")
            lines.extend(["[[plugins.tools]]", *(f"{k}={json.dumps(v)}" for k, v in declared.items()),
                          'schema={type="object"}'])
        return "\n".join(lines) + "\n"

    # The sticker catalogue reads the collection. Only the environment bridge can
    # execute the model's copy_file request against the same Manager.
    bridges = bridge("env", "yuki.sandbox.host_bridge") + bridge("stickers", "yuki.emoji.host_bridge")
    host.env["COLLECTION_QQ"] = key()

    with tempfile.TemporaryDirectory(prefix="w17-") as short, seeing_model() as (url, turns, described):
        socket = str(Path(short) / "m.sock")
        env = dict(host.env, PYTHONPATH=os.pathsep.join(paths), PYTHONDONTWRITEBYTECODE="1")
        manager = subprocess.Popen([sys.executable, "-B", "-c", _MANAGER, str(host.work), socket], env=env,
                                   stdout=subprocess.PIPE, text=True)
        try:
            workspace = Path(manager.stdout.readline().strip())
            check(workspace.is_dir(), "the Manager did not start")
            host.env["YUKI_ENV_MANAGER_SOCKET"] = socket
            host.config.write_text(host.base + f"""
[main]
endpoint="{url}"
model="fixture"
name="Yuki"
merge_ms=2000
root_slots=60
max_output=1000
max_input_units=4000000
vision_input=true
[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage={json.dumps(scene.bot)}
token_env="COLLECTION_QQ"
""" + bridges)
            with host.running():
                room = Room(host.port, host.env["COLLECTION_QQ"])
                try:
                    wait(lambda: scene.rows("SELECT count(*) FROM host_installations WHERE plugin IN ('stickers','env') AND online") == [(2,)],
                         "collection or environment plugin offline")
                    wait(lambda: host.op("qq", "status", "100")["online"], "OneBot offline")
                    collected(trial, scene, room, turns, described, workspace, env, python, result, tool, wait)
                finally:
                    room.close()
        finally:
            manager.terminate()
            manager.wait(timeout=10)
            manager.stdout.close()


def collected(trial, scene, room, turns, described, workspace, env, python, result, tool, wait):
    nodes = "tests/integration/test_sticker_"
    library = "tests/unit/test_sticker_library.py::"
    files, index = workspace / "stickers/qq/files", workspace / "stickers/qq/index"
    files.mkdir(parents=True)

    def terminal(*arguments):
        """The index tool, as Yuki runs it in her terminal."""
        ran = subprocess.run([sys.executable, "-B", str(python / "src/yuki/emoji/sticker_index.py"), "--workspace",
                              str(workspace), *arguments], env=env, capture_output=True, text=True, timeout=30)
        check(ran.returncode == 0, "the index tool refused " + arguments[0])
        return json.loads(ran.stdout)

    def picture(name, content, **marks):
        room.pictures[name] = content
        return dict(type="image", data=dict(file=name, **marks))

    def turn(*segments):
        """The message's event, the turn's first request and what answers it."""
        mid = room.say(*segments)
        body, answer = turns.get(timeout=30)
        event, = scene.rows("SELECT event_id FROM event_locators WHERE native_id=?", mid)[0]
        return event, body, answer

    def step(answer, identity, name, **arguments):
        answer.put([tool(name, identity, **arguments)])
        body, answer = turns.get(timeout=30)
        said = result(body, identity)
        return said.get("data", said), answer

    def text(words):
        return dict(type="text", data=dict(text=words))

    def outcome(event):
        return wait(lambda: scene.rows("SELECT state FROM sticker_sources WHERE event=? AND state!='queued'", event),
                    "sticker not collected")[0][0]

    def entry(content):
        """Where the index has this picture."""
        found = [path for path in index.glob("*.json") if json.loads(path.read_text())["sha256"] == sha(content)]
        check(len(found) == 1, "not one index entry")
        return found[0], json.loads(found[0].read_text())

    with trial.run("sticker saved by hand"):
        content = png(200, 10, 10)
        event, _, answer = turn(picture("by-hand", content, sub_type=0), text("收藏这张"))
        saved, answer = step(answer, "save-original", "copy_file", event_id=event, attachment=0,
                             destination="stickers/qq/files/主动收藏.png")
        answer.put([])
        original = files / "主动收藏.png"
        if "error" in saved or not original.is_file():
            failure = ReplyFailure("copy_file", room.number, event, len(room.fetched), 0, ValueError())
            codes = ("attachment_not_found", "artifact_unavailable", "tool_input_validation_failed",
                     "not_supported", "tool_unavailable", "choose_one_source", "source_changed",
                     "invalid_destination", "permission_denied", "workspace_unavailable")
            failure.diagnostic.update(exists=original.is_file(), refused="error" in saved,
                                      reason=next((code for code in codes if saved.get("error") == code), "other"))
            raise failure
        check(original.read_bytes() == content, "the original bytes changed")
        check(not index.exists() or not list(index.glob("*.json")), "saving a file made an index entry")
        asset = terminal("update", "stickers/qq/files/主动收藏.png", "--tag", "开心", "--tag", "反应")["asset"]
        check(asset["relative_path"] == "stickers/qq/files/主动收藏.png" and asset["tags"] == ["开心", "反应"], "wrong tags")
        check(entry(content)[1]["tags"] == ["开心", "反应"], "tags not written")
        check([one["id"] for one in terminal("search", "--platform", "qq", "开心")["items"]] == [asset["id"]], "not found")
        check(room.fetched == ["by-hand"] and not described, "the picture was fetched again or looked at")
        trial.witness(nodes + "active_collection.py::test_save_original_then_terminal_update_collects_without_inspection",
                      asset=asset["id"], fetched=1)

    with trial.run("sticker sent after it was saved"):
        check(entry(content)[1]["is_sticker"] is False, "a saved picture is called a sticker")
        paths = sorted(files.iterdir())
        event, _, answer = turn(picture("by-hand-again", content, sub_type=1, summary="[别的]"), text("看"))
        check(outcome(event) == "collected", "not collected")
        answer.put([])
        now = entry(content)[1]
        check(now["id"] == asset["id"] and now["is_sticker"] is True and now["tags"] == ["开心", "反应"], "tags changed")
        check(sorted(files.iterdir()) == paths and not described, "copied again or looked at")
        trial.witness(library + "test_native_repeat_updates_only_real_sticker_fact",
                      asset=asset["id"], described=0)

    with trial.run("sticker found from the turn and the history"):
        old, photo, new = png(1, 100, 1), png(1, 1, 100), png(100, 100, 1)
        (files / "previous-name.png").write_bytes(old)
        terminal("update", "stickers/qq/files/previous-name.png")
        before, told, events = len(list(files.iterdir())), {}, {}
        for name, content, marks in (("old", old, dict(sub_type=1)), ("photo", photo, dict(sub_type=0)),
                                     ("new", new, dict(sub_type=1))):
            existed = [path for path in index.glob("*.json") if json.loads(path.read_text())["sha256"] == sha(content)]
            check(bool(existed) == (name == "old"), "wrong index before the message")
            event, body, answer = turn(picture("found-" + name, content, **marks), text("看看 " + name))
            said = json.dumps(body["messages"][-1], ensure_ascii=False)
            told[name], events[name] = said, event
            if name != "photo":
                check(outcome(event) == "collected", "not collected")
            if name == "new":
                fetched = list(room.fetched)
                page, answer = step(answer, "read-history", "read_chat")
                check(room.fetched == fetched, "reading the chat fetched a picture")
            answer.put([])
        for name, content in (("old", old), ("new", new)):
            path, facts = entry(content)
            place = "/workspace/" + str(path.relative_to(workspace))
            check(place in told[name], "the turn does not say where the sticker is")
            history, = [one for one in page["events"] if one["event_id"] == events[name]]
            check(history["attachments"][0]["sticker_index_candidate"] == place, "the history says something else")
            check((workspace / facts["relative_path"]).read_bytes() == content, "not the original")
        check(entry(old)[1]["relative_path"] == "stickers/qq/files/previous-name.png", "a known file got another name")
        check("sticker_index_candidate" not in told["photo"], "a photo is called a sticker")
        history, = [one for one in page["events"] if one["event_id"] == events["photo"]]
        check("sticker_index_candidate" not in history["attachments"][0], "a photo is called a sticker in the history")
        check(len(list(files.iterdir())) == before + 1, "more or fewer files than the one new sticker")
        trial.witness(nodes + "collection_source.py::test_native_collection_discoverable_from_turn_and_one_history_page",
                      events=events)

    with trial.run("sticker whose file is gone"):
        import base64
        loud = png(250, 200, 0)
        (files / "loud.png").write_bytes(loud)
        terminal("update", "stickers/qq/files/loud.png", "--tag", "大笑")

        def illustrate(words):
            event, _, answer = turn(text(words))
            said, answer = step(answer, "send-" + str(event), "send", text=words, sticker=dict(goal="大笑"))
            answer.put([])
            done = """SELECT i.state,i.error FROM social_images i JOIN executions x ON x.id=i.namespace
                      WHERE x.source=? AND i.state NOT IN('pending','chosen','sending')"""
            return wait(lambda: scene.rows(done, event), "sticker not settled")[0]

        def pictures():
            return [base64.b64decode(part["data"]["file"].removeprefix("base64://")) for message in room.sent
                    if isinstance(message, list) for part in message if part["type"] == "image"]
        check(illustrate("来一个")[0] == "confirmed" and pictures() == [loud], "not the chosen sticker")
        versions = "SELECT v.id,b.bytes FROM media_versions v JOIN media_objects b ON b.digest=v.digest WHERE v.digest=?"
        published = scene.rows(versions, sha(loud))
        check(len(published) == 1 and published[0][1] == loud, "nothing was published")
        (files / "loud.png").unlink()
        check(illustrate("再来一个") == ("failed", "emoji_no_candidate") and pictures() == [loud], "chose a missing file")
        check(scene.rows(versions, sha(loud)) == published, "what was published changed")
        trial.witness(library + "test_missing_file_cannot_be_selected_but_published_original_survives",
                      version=published[0][0])


def skills(trial, binary, ext, folder):
    # Only principal/source fixture methods are needed. Reject delegated mock writes.
    sys.path.insert(0, str(ext / "tools/yuki-setup"))
    from manager_check import Host
    from manager.control import Management
    from manager.personal import Personal

    class Principal(Host):
        def apply(self, *args):
            raise AssertionError("fixture effect cannot satisfy an action")

        def read(self, *args):
            raise AssertionError("fixture data cannot satisfy a read")

    folder.mkdir()
    role = Principal()
    store = Personal(Management(binary, folder, role))
    title = "w17-note"
    role.actor = "member"
    op = key()
    new = store.change(None, op, "new", title, 0, purpose="notes", body="one")
    check(new["version"] == 1 and not new["published"] and
          store.change(None, op, "new", title, 0, purpose="notes", body="one") == new, "new replay")
    role.actor = "other"
    check(store.visible(None) == [], "private skill visible to a stranger")
    role.actor = "owner"
    check(store.change(None, key(), "approve", title, 1)["published"], "publish")
    role.actor = "member"
    check(store.change(None, key(), "edit", title, 1, body="two")["version"] == 2, "edit")
    try:
        store.change(None, key(), "edit", title, 1, body="stale")
    except ValueError as error:
        check(str(error) == "version_conflict", "wrong version rejection")
    else:
        raise AssertionError("stale edit succeeded")
    check(store.change(None, key(), "rollback", title, 2, rollback=1)["version"] == 3, "rollback")
    check(store.change(None, key(), "retire", title, 3)["retired"] and not store.visible(None), "retire")
    check(not store.change(None, key(), "restore", title, 3)["retired"], "restore")
    role.actor = "owner"
    reopened = Personal(Management(binary, folder, role))
    check(reopened.export(None, title)["body"] == "one" and reopened.read(None, title, 2)["body"] == "two",
          "wrong durable version")
    # The commands themselves are proved by messages in `knowledge`; this store is the setup manager's own.


def scenarios(root, source, lease):
    import w17_pack
    sys.path.insert(0, str(root / "ext/ci/v4"))
    from assembled_backend import Candidate
    pin = json.loads((root / "chat-source.json").read_bytes())
    raw = (root / "public-coverage.json").read_bytes()
    public = json.loads(raw)
    check(pin["candidate"]["EXT"] == source["extension"]["commit"]
          and pin["candidate"]["CORE"] == source["host_commit"]
          and pin["upstream"] == public["commit"] == w17_pack.YUKI
          and pin["inventory_sha256"] == sha(raw) and pin["driver_sha256"] == sha(Path(__file__).read_bytes()),
          "mixed chat candidate")
    check(sha((root / "peer.py").read_bytes()) == pin["peer_sha256"], "unmatched OneBot peer")
    commands, aliases = inventory(public)
    pin.update(image=os.environ["YUKI_WIN_IMAGE"], snapshot=os.environ["YUKI_SOURCE_SNAPSHOT_SHA256"])

    def guard():
        check(lease.still_held(), "lost chat lease")

    guard()
    (Path(os.environ["CARGO_HOME"]) / "config.toml").write_text(
        '[source.crates-io]\nreplace-with = "rsproxy-sparse"\n[source.rsproxy-sparse]\n'
        'registry = "sparse+https://rsproxy.cn/index/"\n')
    w17_pack.build_host(root, source["host_commit"])
    pin["host_sha256"] = os.environ["YUKI_HOST_SHA256"]
    guard()
    cmd = ["cargo", "build", "--locked", "--profile", "ci", "--bin", "yuki-setup", "-p", "yuki-setup"]
    with (OUT / "authority-build.txt").open("xb") as log:
        subprocess.run(cmd, cwd=root / "ext", stdout=log, stderr=subprocess.STDOUT, check=True)
    binary = Path(os.environ["CARGO_TARGET_DIR"]) / "ci/yuki-setup"
    pin.update(authority_sha256=sha(binary.read_bytes()), build=cmd, lock_sha256=sha((root / "ext/Cargo.lock").read_bytes()))

    trial = Trial(root, guard)
    lanes = {**{k: k for k in commands}, **aliases}
    policies = {}
    with ThreadPoolExecutor(max_workers=min(8, len(os.sched_getaffinity(0)))) as pool:
        jobs = {k: pool.submit(authorize, binary, k, target, commands[target], guard) for k, target in lanes.items()}
        for name, future in jobs.items():
            guard()
            policies[name] = future.result()

    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        base = Path(tmp)
        with trial.run("skills"):
            skills(trial, binary, root / "ext", base / "skills")
        for name, case in (("controls", controls), ("management", management),
                           ("knowledge", knowledge), ("models", models),
                           ("settings", settings), ("operations", operations),
                           ("plugins", plugins), ("stickers", stickers), ("work", work),
                           ("groups", groups), ("forget", forget),
                           ("night", lambda t, s: night(t, s, root / "ext")),
                           ("collection", lambda t, s: collection(t, s, root / "ext")),
                           ("memory", lambda t, s: memory(t, s, False)),
                           ("admin-memory", lambda t, s: memory(t, s, True))):
            with trial.run(name):
                case(trial, Scene(base / name))
    guard()
    check(sha(binary.read_bytes()) == pin["authority_sha256"], "changed authority")
    folder = OUT / "chat"
    folder.mkdir()
    results, pending, gaps = {}, {}, {}
    check(trial.actions.keys() <= lanes.keys(), "unmapped positive case")
    for n, (name, target) in enumerate(lanes.items()):
        item = ("chat_aliases/" if name in aliases else "chat/") + name.lstrip("/")
        owner = commands[target]["owner"]
        actions = trial.actions.get(name, [])
        policy = policies[name]
        if policy["gaps"]:
            gaps[item] = policy["gaps"]
        reason = None
        if not actions:
            reason = "no verified command effect or response on this candidate"
        elif policy["gaps"]:
            reason = "authority contract differs"
        path = f"chat/{n+1:03}.json"
        digest = emit(OUT / path, dict(**pin, id=item, command=name, owner=owner, policy=policy,
                                      actions=actions, pending=reason))
        if reason:
            pending[item] = dict(reason=reason, file=path, sha256=digest)
        else:
            results[item] = dict(candidate=pin["candidate"], upstream=pin["upstream"], owner=owner, status="passed",
                                 file=path, sha256=digest, scope=actions[0]["layer"])
    check(len(results) + len(pending) == 279, "incomplete chat ledger")
    emit(OUT / "chat-summary.json", dict(**pin, preflights=len(policies), effects=len(trial.actions),
         verified=len(results), pending=pending, authority_gaps=gaps, failures=trial.failures, upstream_nodes=trial.nodes,
         status="FAILED" if trial.failures else "PREPARATION_ONLY" if pending or gaps else "PASS"))
    check(not trial.failures, "one or more chat scenarios failed")
    emit(OUT / "chat-results.json", dict(**pin, results=results))
    check(source["preparation"] or not (pending or gaps), "incomplete E63")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        import w17_pack
        sys.exit(w17_pack.guest(sys.argv[2], scenarios))
    sys.exit(launch())
