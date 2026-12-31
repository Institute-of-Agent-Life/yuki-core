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
    import win_backend_focus as backend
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
    args.carry_uv = False
    args.ext_tree = args.ext.resolve()
    args.host_commit, args.cards, args.delta = "HEAD", [], False
    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        source = backend.pack(args.core.resolve(), args, stream)
        check(not source["extension"]["dirty"], "expected a clean EXT candidate")
        candidate = dict(CORE=source["host_commit"], EXT=source["extension"]["commit"],
                         DESK=backend.git(args.desk, "rev-parse", "HEAD^{commit}").decode().strip())
        name = "audit/public-coverage.json"
        raw = (BOOK / name).read_bytes()
        check(raw == backend.git(args.core, "show", candidate["CORE"] + ":docs/taskbook/main/" + name),
              "unmatched chat contract")
        inventory(json.loads(raw))
        with zipfile.ZipFile(stream, "a", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("w17_chat.py", Path(__file__).read_bytes())
            archive.writestr("public-coverage.json", raw)
            peer = backend.git(args.core, "show", candidate["CORE"] + ":tests/peers/onebot/peer.py")
            archive.writestr("peer.py", peer)
            archive.writestr("chat-source.json", json.dumps(dict(candidate=candidate, upstream=backend.YUKI,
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

    def observe(self, name, layer, **observed):
        self.actions.setdefault(name, []).append(dict(layer=layer, **observed))

    @contextmanager
    def run(self, name):
        self.guard()
        before = set(self.actions)
        try:
            yield
        except Exception as exc:
            tb = exc.__traceback__
            while tb.tb_next and tb.tb_next.tb_frame.f_code is not check.__code__:
                tb = tb.tb_next
            self.failures[name] = dict(type=type(exc).__name__, source=Path(tb.tb_frame.f_code.co_filename).name,
                                       line=tb.tb_lineno)
            for path in self.actions.keys() - before:
                del self.actions[path]
        self.guard()


class Scene:
    def __init__(self, directory):
        from assembled_backend import Candidate
        directory.mkdir()
        self.host = host = Candidate(directory)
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
        result, = self.rows("""SELECT o.payload FROM memory_command_events c JOIN operations o
                               ON o.namespace=c.execution AND o.operation_id='memory-reply:'||c.event
                               WHERE c.event=? AND o.target='send'""", event)
        return json.loads(result[0])["text"]


def memory(trial, scene, admin):
    prefix = "/ai admin memory" if admin else "/ai memory"
    with scene.host.running():
        def submit(action, args="", **kw):
            text = " ".join(part for part in [prefix, action, args] if part)
            event = scene.send(text, **kw)["event"]
            return event, scene.answer(event)

        if admin:
            _, denied = submit("add", "forbidden")
            check(not scene.rows("SELECT id FROM memory_facts") and "無法使用" in denied, "unprivileged write")
            scene.host.op("person", "set-admin", scene.actor, "true")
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
        trial.observe(prefix + " show", "Rust ingress", foreign_read_refused=True)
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
        if admin:
            scene.host.op("person", "set-admin", scene.actor, "false")
            check("無法使用" in submit("add", "denied again")[1], "revocation ignored")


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

    with scripted(scene.host):
        def control(command):
            event = scene.send(command)["event"]
            sql = "SELECT command,generation FROM main_controls WHERE event=?"
            wait(lambda: scene.rows(sql, event), "control not committed")
            row, = scene.rows(sql, event)
            check(row[0] == command, "wrong control")
            return row[1]

        before = control("/ai help")
        after = control("/ai new")
        check(after == before + 1 and control("/ai help") == after, "wrong window transition")
        trial.observe("/ai new", "Rust ingress", generation_before=before, generation_after=after)
        trial.observe("/ai help", "Rust ingress", generation_after=after, response_pending=True)
        event = scene.send("/ai compact private focus")["event"]
        wait(lambda: scene.rows("SELECT focus FROM compact_manual WHERE event=?", event), "missing manual request")
        check(scene.rows("SELECT focus FROM compact_manual WHERE event=?", event) == [("private focus",)],
              "wrong manual request")
        trial.observe("/ai compact", "Rust ingress", event=event, focus_bound=True, completion_pending=True)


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
        commands = [("/ai admin group current disable", 201, "group control: denied"),
                    ("/ai off", 200, "group control: disabled"),
                    ("/ai on", 200, "group recovery: enabled"),
                    ("/ai admin group current disable", 200, "group control: disabled"),
                    ("/ai admin group current enable", 200, "group recovery: enabled")]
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
            enabled = expected.endswith("enabled")
            check(state == ([] if user == 201 else [(None, int(enabled))]), "wrong group state")
            check(not enabled or probed, "missing membership check")
            trial.observe(paths.get(command, command), "Rust OneBot loopback", input=command, reply=expected,
                          switch=state, membership_check=probed)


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
    for action in ("new", "approve", "edit", "rollback", "retire", "restore", "export"):
        trial.observe("/ai admin skill " + action, "SQLite skill adapter with synthetic principal",
                      wire_pending=True, versions=3, replay=True, stale_edit_refused=True)


def scenarios(root, source, lease):
    import driver
    sys.path.insert(0, str(root / "ext/ci/v4"))
    from assembled_backend import Candidate
    pin = json.loads((root / "chat-source.json").read_bytes())
    raw = (root / "public-coverage.json").read_bytes()
    public = json.loads(raw)
    check(pin["candidate"]["EXT"] == source["extension"]["commit"]
          and pin["candidate"]["CORE"] == source["host_commit"]
          and pin["upstream"] == public["commit"] == driver.YUKI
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
    driver.build_host(root, source["host_commit"])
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
        for name, case in (("controls", controls), ("groups", groups), ("forget", forget),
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
        elif any(a.get("wire_pending") for a in actions):
            reason = "adapter verified, chat routing pending"
        elif target == "/ai help":
            reason = "control dispatched, help response pending"
        elif target == "/ai compact":
            reason = "manual focus persisted, public compression completion pending"
        elif target.startswith("/ai admin memory ") and commands[target].get("who") == "self":
            reason = "Host requires administrator, upstream allows self"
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
         verified=len(results), pending=pending, authority_gaps=gaps, failures=trial.failures,
         status="FAILED" if trial.failures else "PREPARATION_ONLY" if pending or gaps else "PASS"))
    check(not trial.failures, "one or more chat scenarios failed")
    emit(OUT / "chat-results.json", dict(**pin, results=results))
    check(source["preparation"] or not (pending or gaps), "incomplete E63")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        import driver
        driver.scenarios = scenarios
        sys.exit(driver.guest(sys.argv[2]))
    sys.exit(launch())
