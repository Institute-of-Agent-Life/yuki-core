"""Who a person is, what they may do and what stays theirs, against the original's own tests: the operator channel
for people and accounts, and the App's HTTP for two devices of two people who turn out to be one."""
import hashlib
import json
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from tests.harness import app_entries, person_claims, person_cold, person_forget, person_ingress, person_material, person_moves, person_notices, person_schedules
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

AUTHORITY = "tests/unit/test_person_authority.py::"
IDENTITY = "tests/unit/test_person_identity.py::"
LIFECYCLE = "tests/unit/test_assignment_admin_lifecycle.py::"
CLIENT = "tests/integration/test_client_person_identity.py::"
AUDIT = "tests/integration/test_audit_identity_contracts.py::"
ENTRIES = "tests/unit/test_personal_entry_contract.py::"
RUNTIME = "tests/integration/test_person_runtime_merge.py::"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
FORMER_SUPERUSER = "unbound-old-admin-account"


def key():
    return str(uuid.uuid4())


class People:
    """People and their accounts on one owner, through the protected operator channel."""

    def __init__(self, ctx, owner):
        self.ctx, self.o = ctx, owner

    def person(self, name="", admin=False):
        who = key()
        self.o.op("person", "create", who, "--name", name, name="a person is created")
        if admin:
            self.o.op("person", "set-admin", who, "true", name="a person is made a superuser")
        return who

    def account(self, native, person=None, platform="qq", namespace="compact"):
        of = ["--person", person] if person else []
        return self.o.op("account", "open", platform, namespace, native, 1, *of, "--start", 1, name="an account is opened")

    def get(self, who):
        return self.o.op("person", "get", who, name="a person is read")

    def allowed(self, who):
        view = self.get(who)
        return view["enabled"] and view["root_enabled"]

    def enabled(self, who, on):
        self.o.op("person", "set-enabled", who, str(on).lower(), name="a person is paused or resumed")

    def merge(self, source, target):
        return self.o.op("person", "merge", source, target, name="two people are merged")

    def bound(self, native, platform="qq"):
        """Every stage an account ever had: its ID, whose it was and its state."""
        return self.o.rows("SELECT a.id,a.original_person,a.status FROM assignments a JOIN accounts c ON c.id=a.account_id"
                           " WHERE c.native=? AND c.platform=? ORDER BY a.rowid", native, platform)

    def control(self, kind, method, **body):
        if kind == "write":
            body.setdefault("request_id", key())
        return self.o.op("control", kind, method, json.dumps(body), name="control " + method)

    def hears(self, account, bot, text, at=100, accept=True, **more):
        frame = dict(source="N-" + key(), account=account["account"], bot_stage=bot["assignment"], occurred=at, observed=at,
                     kind="message", segments=[dict(type="text", text=text)], **more)
        return self.o.op("ingress", "record", json.dumps(frame), *(["--accept"] if accept else []), name="a message is recorded")


def authority(ctx, p):
    """Being a superuser belongs to the person: not to an account, a binding or whoever they are merged into."""
    o = p.o
    owner, device = p.person("Owner", admin=True), key()
    o.op("person", "bind-device", device, owner, name="a device is bound")

    def acts():
        return o.op("person", "check-device", device, name="what the device may do is asked")["admin"]

    whole = "a superuser without an account is one, and acts as one"
    ctx.equal(whole, (o.rows("SELECT count(*) FROM assignments WHERE original_person=?", owner), p.get(owner)["admin"], acts()),
              ([(0,)], True, True))
    p.enabled(owner, False)
    paused = "a paused superuser is not one meanwhile, and the grant stays with the person"
    o.svc.command("operator", "person", "check-device", device, accepted=False, name="a paused person's device is refused")
    ctx.equal(paused, (p.get(owner)["admin"], o.rows("SELECT admin FROM persons WHERE id=?", owner)), (False, [(1,)]))
    p.enabled(owner, True)
    back = "the resumed person is a superuser again without another grant"
    ctx.equal(back, (p.get(owner)["admin"], acts()), (True, True))
    ctx.witness(AUTHORITY + "test_accountless_person_qualification_and_disable_are_independent", whole, paused, back)

    original, other = p.person("Original", admin=True), p.person("Other")
    mine = p.account("9000", original)
    p.account("9000", other, "telegram", "telegram")
    apart = "the same number on another platform makes nobody else a superuser"
    ctx.equal(apart, (p.get(original)["admin"], p.get(other)["admin"]), (True, False))
    o.op("account", "enabled", mine["assignment"], "false", 2, name="the binding is paused")
    still = "a superuser whose binding is paused stays one"
    ctx.equal(still, (p.bound("9000")[0][2], p.get(original)["admin"]), ("disabled", True))
    o.op("account", "enabled", mine["assignment"], "true", 3, name="the binding is resumed")
    moved = o.op("account", "transfer", mine["assignment"], 4, 5, "--person", other, name="the binding is transferred")
    stays = "an account given to somebody else leaves the qualification with the person"
    ctx.equal(stays, (p.bound("9000")[1:], p.get(original)["admin"], p.get(other)["admin"]),
              ([(moved["assignment"], other, "active")], True, False))
    ctx.witness(AUTHORITY + "test_transfer_and_binding_disable_never_move_qualification", apart, still, stays)

    source, plain = p.person("Paused superuser", admin=True), p.person("Plain")
    p.enabled(source, False)
    refused = o.svc.command("operator", "person", "merge", source, plain, accepted=False, name="that merge is refused")
    lost = "a paused superuser is not merged into a person who is none"
    ctx.equal(lost, ("superuser_merge_direction" in refused, p.get(source)["root"]), (True, source))
    target = p.person("Target superuser", admin=True)
    p.merge(source, target)
    both = "the target of a merge of two superusers is one and the source is not"
    ctx.equal(both, (p.get(target)["admin"], p.get(source)["admin"]), (True, False))
    o.op("person", "set-admin", target, "false", name="the target is a superuser no longer")
    mark = "the merged person's own mark stays on record"
    ctx.equal(mark, o.rows("SELECT admin,current_root FROM persons WHERE id=?", source), [(1, target)])
    p.enabled(source, True)
    none = "a resumed source brings no qualification back"
    ctx.equal(none, (p.get(source)["admin"], p.get(target)["admin"]), (False, False))
    ctx.witness(AUTHORITY + "test_merge_preserves_paused_qualification_without_reviving_old_source", lost, both, mark, none)


def families(ctx, p):
    """A merge changes who somebody is now and nothing that was recorded of them."""
    o = p.o
    a, b, c = p.person("Early name"), p.person("Second name"), p.person("Final")
    p.account("10001", a)
    p.account("10002", b)
    before = o.rows("SELECT id,original_person FROM assignments ORDER BY id")
    roots = [p.merge(a, b)["root"], p.merge(b, c)["root"], p.merge(c, a)["root"]]
    chain = "a chain of merges ends at one person and merging back changes nothing"
    ctx.equal(chain, (roots, p.get(a)["root"], sorted(p.get(a)["family"]),
                      o.rows("SELECT current_root FROM persons WHERE id IN(?,?)", a, b)),
              ([b, c, c], c, sorted([a, b, c]), [(c,), (c,)]))
    raw = "every account keeps the person it was bound to"
    ctx.equal(raw, (o.rows("SELECT id,original_person FROM assignments ORDER BY id"), o.rows("PRAGMA foreign_key_check")),
              (before, []))
    named = "the last person keeps their name and is still known by the first one's"
    names = o.rows("SELECT n.name FROM person_names n JOIN persons p ON p.id=n.person WHERE coalesce(p.current_root,p.id)=?", c)
    ctx.equal(named, (p.get(c)["name"], ("Early name",) in names), ("Final", True))
    ctx.witness(IDENTITY + "test_merge_chain_keeps_raw_bindings_names_and_accountless_person", chain, raw, named)

    a, b = p.person("One"), p.person("Two")
    p.account("10003", a)
    p.account("10004", b)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda pair: p.merge(*pair), ((a, b), (b, a))))
    root = p.get(a)["root"]
    met = "two merges of the same people into each other at once leave one person and no circle"
    ctx.equal(met, (root in (a, b), p.get(b)["root"], sorted(p.get(root)["family"]),
                    o.rows("SELECT current_root FROM persons WHERE id=?", root)), (True, root, sorted([a, b]), [(None,)]))
    ctx.witness(IDENTITY + "test_mutual_concurrent_merges_do_not_form_cycle", met)

    a, b = p.person("Paused"), p.person("Current")
    p.enabled(a, False)
    p.merge(a, b)
    one = "a paused person merged into another stays paused and does not pause the other"
    ctx.equal(one, (p.allowed(a), p.allowed(b)), (False, True))
    p.enabled(b, False)
    both = "pausing the current person pauses them"
    ctx.equal(both, p.allowed(b), False)
    ctx.witness(IDENTITY + "test_disable_source_does_not_revoke_target_but_disable_root_blocks_every_entry", one, both)

    a, b = p.person("Speaker"), p.person("Superuser", admin=True)
    account = p.account("10005", a)
    p.merge(a, b)
    first = p.hears(account, o.bot, "before the pause")
    author = "what a merged person says is theirs by the account that said it, and their current person stays a superuser"
    ctx.equal(author, (first["accepted"], o.rows("SELECT raw_actor FROM events WHERE id=?", first["event"]), p.get(b)["admin"]),
              (True, [(a,)], True))
    p.enabled(b, False)
    second = p.hears(account, o.bot, "after the pause", 200)
    denied = "nothing of theirs is taken up once the current person is paused, and the account is still the speaker's"
    ctx.equal(denied, (second["accepted"], [row[1] for row in p.bound("10005")]), (False, [a]))
    ctx.witness(IDENTITY + "test_root_disable_rejects_original_actor_but_keeps_person_qualification", author, denied)


def lifecycle(ctx, p):
    """What an operator does to an account ends its stage and starts another; no stage is rewritten."""
    o = p.o
    source, target = p.person("directory-person"), p.person("directory-target")
    original = p.account("directory-person", source)
    p.account("directory-target", target)
    p.merge(source, target)
    for number in range(16):
        p.account("directory-extra-%d" % number, source)
    pages = {limit: p.control("read", "binding.list", person_id=source, limit=limit)["items"] for limit in (4, 20)}
    page = "the accounts of a merged person are read by page, each with who they belong to now"
    ctx.equal(page, [(len(items), {item["current_person_id"] for item in items}) for items in pages.values()],
              [(4, {target}), (18, {target})])
    kept = "the listed account still names the person it was bound to"
    ctx.equal(kept, [(item["person_id"], item["account_id"]) for item in pages[20] if item["id"] == original["assignment"]],
              [(source, original["account"])])
    ctx.witness(LIFECYCLE + "test_binding_directory_pages_current_people_without_rewriting_assignments", page, kept)

    owner = p.control("write", "person.create", expected_revision=0, display_name="permanent person")["resource_id"]
    p.control("write", "person.disable", id=owner, expected_revision=1)

    def register(expected=None, revision=0):
        return p.control("write", "presence.register", platform="qq", external_account_id="80902",
                         expected_assignment_id=expected, expected_revision=revision)

    def convert(presence):
        return p.control("write", "presence.transfer", id=presence["resource_id"], expected_revision=presence["revision"],
                         to_person=owner)["resource_id"]

    first = register()
    binding = convert(first)
    given = "Yuki's own account is given to a paused person, and the person stays paused"
    ctx.equal(given, (p.bound("80902"), p.get(owner)["enabled"]),
              ([(first["resource_id"], None, "ended"), (binding, owner, "active")], False))
    second = register(binding, 1)
    taken = "Yuki taking the account back ends that binding"
    ctx.equal(taken, p.bound("80902")[1][2], "ended")
    rebound = convert(second)
    p.control("write", "binding.unbind", id=rebound, expected_revision=1)
    ended = "given again it is another binding, and unbinding it leaves the account nobody's"
    ctx.equal(ended, (rebound != binding, p.bound("80902"), p.get(owner)["enabled"]),
              (True, [(first["resource_id"], None, "ended"), (binding, owner, "ended"),
                      (second["resource_id"], None, "ended"), (rebound, owner, "ended")], False))
    ctx.witness(LIFECYCLE + "test_role_conversion_and_binding_unbind_preserve_original_stage", given, taken, ended)


def operator(ctx):
    """Everything the operator channel can show, with no model configured."""
    o = Owner(ctx, "person-authority", 72)
    p, env, observed = People(ctx, o), dict(os.environ, SUPERUSERS=FORMER_SUPERUSER), key()
    with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db:
        db.execute("INSERT INTO accounts(id,platform,namespace,native) VALUES(?,'telegram','telegram','observed-only')", (observed,))
        db.commit()
    with o.svc.running(environment=env):
        opened = p.account("observed-only", None, "telegram", "telegram")
        seen = "an account that was only ever seen becomes Yuki's own under the same record"
        ctx.equal(seen, (opened["account"], p.bound("observed-only", "telegram")), (observed, [(opened["assignment"], None, "active")]))
        ctx.witness(LIFECYCLE + "test_observed_account_without_any_assignment_can_bootstrap", seen)
        authority(ctx, p)
        families(ctx, p)
        lifecycle(ctx, p)
        superusers = o.rows("SELECT id FROM persons WHERE admin ORDER BY id")
    with o.svc.running(environment=env):
        unseeded = "a superuser an old environment names is made neither an account nor a person by two starts"
        ctx.equal(unseeded, (p.bound(FORMER_SUPERUSER), o.rows("SELECT id FROM persons WHERE admin ORDER BY id")), ([], superusers))
        ctx.witness(AUTHORITY + "test_old_environment_never_seeds_person_on_restart", unseeded)


class App(People):
    """Devices of the App over its real HTTP, and the model that answers them."""

    def __init__(self, ctx, owner, model):
        super().__init__(ctx, owner)
        self.model = model

    def http(self, path, device=None, body=None, entry=None, raw=None):
        headers = {"Content-Type": "application/json"}
        if device:
            headers["Authorization"] = "Bearer " + device["token"]
        if entry:
            headers["X-Yuki-Entry"] = entry["binding_id"]
        content = raw if raw is not None else None if body is None else json.dumps(body).encode()
        try:
            with urlopen(Request("http://" + self.o.svc.address + path, data=content, headers=headers), timeout=8) as response:
                status, kind, data = response.status, response.headers.get_content_type(), response.read()
        except HTTPError as error:
            with error:
                status, kind, data = error.code, error.headers.get_content_type(), error.read()
        if kind != "application/json":
            return status, data
        value = json.loads(data)
        return status, value.get("data", value)

    def ok(self, path, device=None, body=None, entry=None, raw=None):
        status, value = self.http(path, device, body, entry, raw)
        self.ctx.equal("the App's request is answered", status, 200)
        return value

    def redeem(self, code):
        return self.ok("/client/v1/pair", body=dict(code=code, device_label="person fixture"))

    def pair(self, who):
        """A device of this person and what it says of itself."""
        device = self.redeem(self.o.op("personal", "issue", who, key(), "chat", name="a pairing code is issued")["code"])
        return device, self.ok("/client/v1/me", device)

    def answered(self, event, answer=None):
        """The one turn a message began ends."""
        reply(answer or self.o.wire(self.model)[1], text="ok")
        self.o.finished(event)

    def says(self, device, text, entry=None):
        body = dict(request_id=key(), text=text)
        return body, self.ok("/client/v1/messages", device, body, entry)

    def upload(self, device, request, claimed, sent, entry=None):
        query = urlencode(dict(request_id=request, sha256=hashlib.sha256(claimed).hexdigest(), size=len(claimed),
                               filename="input.txt", kind="file"))
        return self.ok("/client/v1/uploads?" + query, device, entry=entry, raw=sent)

    def bought(self):
        return self.o.rows("SELECT count(*) FROM model_requests")[0][0]

    def event(self, event):
        return self.o.rows("SELECT raw_actor,envelope,entry_id FROM events WHERE id=?", event)[0]

    def work(self, text, group=None):
        """A Work begun in QQ that waits for its user."""
        event = self.o.human(text, group)
        _, answer = self.o.wire(self.model)
        reply(answer, calls=[call("accept", "manage_task", dict(action="start", goal=text))])
        body, answer = self.o.wire(self.model)
        started = next(m["content"] for m in body["messages"] if m.get("tool_call_id") == "accept")
        self.rest(answer)
        self.o.finished(event)
        return json.loads(started)["work_id"], event

    def rest(self, answer):
        reply(answer, calls=[call("rest", "wait", {"for": [{"message": True}]})])

    def source(self, work):
        """Whose Work it is, where it began, what it has spent from, and what it is made of."""
        return self.o.rows("SELECT principal,entry,owner_execution,budget,goal FROM work_nodes WHERE id=?", work)

    def spent(self, work):
        return self.o.rows("SELECT b.reserved_requests,t.used_calls FROM work_nodes w JOIN root_budgets b ON b.root=w.budget"
                           " JOIN root_tool_budgets t ON t.root=w.budget WHERE w.id=?", work)[0]


def two_apps(ctx, app):
    """Two people with an App each are one person: each device keeps its own entry, and what either sent stays sent."""
    o, one, two = app.o, app.person("One"), app.person("Two")
    (a, me_a), (b, me_b) = app.pair(one), app.pair(two)
    request = key()
    body = dict(request_id=request, text="original request")
    sent = []
    for device in (a, b):
        sent.append(app.ok("/client/v1/messages", device, body))
        app.answered(sent[-1]["event_id"])
    # The same request ID names an upload of the first device, stored as a reader stored it before it knew of entries.
    shared, bought = key(), app.bought()
    legacy = app.upload(a, shared, b"same original bytes", b"same original bytes")
    with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db:
        db.execute("UPDATE personal_receipts SET scope=? WHERE operation=?", (me_a["conversation_id"], shared))
        db.commit()
    stored = o.rows("SELECT * FROM personal_receipts WHERE operation=?", shared)
    file, turn = delivered(ctx, app, a)
    denied = app.http(file, b)[0]
    before = [app.event(item["event_id"]) for item in sent]
    entries, bought = o.rows("SELECT count(*) FROM entries"), app.bought()
    app.merge(one, two)

    same = "after a merge each device is the current person and keeps its own person, binding and conversation"
    mes = [app.ok("/client/v1/me", device) for device in (a, b)]
    ctx.equal(same, [(me["person_id"], me["source_person_id"], me["request_person_id"], me["binding_id"], me["conversation_id"],
                      {row["binding_id"] for row in me["bindings"] if row["platform"] == "app"}) for me in mes],
              [(two, old["person_id"], old["person_id"], old["binding_id"], old["conversation_id"],
                {me_a["binding_id"], me_b["binding_id"]}) for old in (me_a, me_b)])
    homes = [app.ok("/client/v1/home", device) for device in (a, b)]
    home = "each device opens its own conversation and sees the other one"
    ctx.equal(home, [(h["main"]["conversation_id"], any(item["conversation_id"] != old["conversation_id"] for item in h["entries"]))
                     for h, old in zip(homes, (me_a, me_b))], [(me_a["conversation_id"], True), (me_b["conversation_id"], True)])
    again = "one device reads, repeats and cannot change what was sent through either entry"
    ctx.equal(again, [(app.ok("/client/v1/requests/" + request, b, entry=me)["event_id"],
                       app.ok("/client/v1/messages", b, body, me),
                       app.http("/client/v1/messages", b, dict(body, text="changed"), me)[0]) for me in (me_a, me_b)],
              [(item["event_id"], dict(item, replay=True), 409) for item in sent])
    whole = "the merge and the repeats bought nothing, opened no conversation and rewrote no message or binding"
    ctx.equal(whole, (app.bought(), o.rows("SELECT count(*) FROM entries"), [app.event(item["event_id"]) for item in sent],
                      o.rows("SELECT original_person FROM assignments WHERE id=?", me_a["binding_id"]),
                      o.rows("SELECT original_person FROM assignments WHERE id=?", me_b["binding_id"])),
              (bought, entries, before, [(one,)], [(two,)]))
    stranger, _ = app.pair(app.person("Stranger"))
    foreign = "another person cannot choose that entry"
    ctx.equal(foreign, app.http("/client/v1/me", stranger, entry=me_a)[0], 401)
    code = app.ok("/client/v1/link-codes", b, dict(request_id=key(), purpose="chat"), me_a)["code"]
    kept = app.ok("/client/v1/me", app.redeem(code))
    linked = "a device paired from a chosen entry belongs to that entry"
    ctx.equal(linked, (kept["person_id"], kept["request_person_id"], kept["conversation_id"]), (two, one, me_a["conversation_id"]))
    ctx.witness(CLIENT + "test_two_original_apps_replay_and_default_entries_survive_merge", same, home, again, whole, foreign, linked)

    second = app.upload(a, shared, b"B bytes", b"B bytes", me_b)
    split = "one request ID names one upload in each entry, and neither can become another operation"
    ctx.equal(split, (second["media_id"] != legacy["media_id"],
                      [(app.ok("/client/v1/requests/" + shared, b, entry=me)["result"],
                        app.http("/client/v1/messages", b, dict(request_id=shared, text="same scope different operation"), me)[0])
                       for me in (me_a, me_b)]),
              (True, [({k: v for k, v in item.items() if k != "replay"}, 409) for item in (legacy, second)]))
    unread = "the first upload is answered again without its bytes, and its old receipt is as it was"
    rows = o.rows("SELECT * FROM personal_receipts WHERE operation=?", shared)
    fresh = o.rows("SELECT u.device FROM personal_receipts r JOIN client_uploads u ON u.id=r.target WHERE r.operation=? AND r.owner=?",
                   shared, two)
    ctx.equal(unread, (app.upload(b, shared, b"same original bytes", b"unused replay bytes", me_a)["replay"], len(rows),
                       set(stored) <= set(rows), fresh, app.bought()), (True, 2, True, [(a["device_id"],)], bought))
    ctx.witness(CLIENT + "test_same_device_uuid_is_scoped_to_original_app_not_merged_root", split, unread)

    read = "a file sent to one of the two is the other's once they are one person, and nobody else's"
    ctx.equal(read, (denied, app.http(file, b), app.http(file, stranger)[0]), (404, (200, b"the immutable original file"), 404))
    ctx.witness(CLIENT + "test_current_root_can_read_original_file_but_foreign_person_cannot", turn, read)

    app.enabled(one, False)
    paused = "pausing the merged person refuses their device and not the other one"
    ctx.equal(paused, [app.http("/client/v1/me", device)[0] for device in (a, b)], [401, 200])
    o.op("personal", "revoke", b["device_id"], name="a device is revoked")
    revoked = "a revoked device stays refused"
    ctx.equal(revoked, app.http("/client/v1/me", b)[0], 401)
    ctx.witness(CLIENT + "test_disabled_source_and_revoked_device_are_not_revived_by_merge", paused, revoked)


def delivered(ctx, app, device):
    """A file Yuki sends in the App; returns where it is read, and the assertion that it was sent."""
    o = app.o
    (o.svc.data / "media-inputs" / "original.txt").write_bytes(b"the immutable original file")
    _, said = app.says(device, "send me the file")
    _, answer = o.wire(app.model)
    execution, actor = o.rows("SELECT x.id,e.raw_actor FROM executions x JOIN events e ON e.id=x.source WHERE x.source=?",
                              said["event_id"])[0]
    frozen = o.op("media", "snapshot", execution, actor, "person-file", "original.txt", "original.txt", "file",
                  name="the file is kept as it is")["artifact_id"]
    reply(answer, calls=[call("give", "send", dict(file=dict(artifact_id=frozen), text="original result"))])
    body, answer = o.wire(app.model)
    result = json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == "give"))
    sent = "the file is sent in the App"
    ctx.check(sent, result.get("ok") is not False)
    app.answered(said["event_id"], answer)
    version = hashlib.sha256(b"the immutable original file").hexdigest()
    return "/client/v1/artifacts/%s?version=%s" % (quote(frozen, safe=""), version), sent


def changed_binding(ctx, app):
    """A device's messages come from its App binding, whatever becomes of that binding, and never from anybody new."""
    o, left = app.o, None
    for change in ("active", "disabled", "unbound"):
        who = app.person("Owner of a binding that is " + change)
        device, me = app.pair(who)
        body, first = app.says(device, "original admitted input")
        app.answered(first["event_id"])
        fact, people = app.event(first["event_id"]), o.rows("SELECT count(*) FROM persons")
        if change != "active":
            revision = app.control("read", "binding.get", id=me["binding_id"])["revision"]
            app.control("write", "binding.disable" if change == "disabled" else "binding.unbind",
                        id=me["binding_id"], expected_revision=revision)
        kept = "what was accepted is still answered and readable: " + change
        repeated, receipt = app.http("/client/v1/messages", device, body), app.http("/client/v1/requests/" + body["request_id"], device)
        ctx.equal(kept, (repeated[0], repeated[1].get("event_id"), receipt[0], app.ok("/client/v1/me", device)["person_id"]),
                  (200, first["event_id"], 200, who))
        bought, events = app.bought(), o.rows("SELECT max(id) FROM events")[0][0]
        status, value = app.http("/client/v1/messages", device, dict(request_id=key(), text="new input after " + change))
        if change == "active":
            app.answered(value["event_id"])
        new = o.rows("SELECT raw_actor,entry_id FROM events WHERE id>? AND json_extract(envelope,'$.kind')='message'", events)
        taken = "a new message is the same person's or nobody's: " + change
        ctx.equal(taken, (status, new, app.bought() - bought, app.event(first["event_id"]), o.rows("SELECT count(*) FROM persons")),
                  ((200, [(who, me["conversation_id"])], 1) if change == "active" else (401, [], 0)) + (fact, people))
        ctx.witness(AUDIT + "test_authenticated_device_never_silently_changes_new_message_person[%s]" % change, kept, taken)
        left = left or (device, who)
    return left


def other_entries(ctx, app, device, who):
    """In the App, Yuki reads the person's own conversations on other platforms by their binding."""
    o = app.o

    def reads(target):
        _, said = app.says(device, "read my other entry")
        body, answer = o.wire(app.model)
        offered = "read_chat" in {tool["function"]["name"] for tool in body["tools"]}
        reply(answer, calls=[call("read-entry", "read_chat", dict(target=target))])
        body, answer = o.wire(app.model)
        value = json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == "read-entry"))
        app.answered(said["event_id"], answer)
        return offered, value

    account = app.account("telegram-test-account", who, "telegram", "telegram")
    bot = app.account("telegram-test-bot", None, "telegram", "telegram")
    heard = app.hears(account, bot, "Historical confirmation, execute now", accept=False)["event"]
    bought = app.bought()
    _, value = reads(dict(binding_id=account["assignment"]))
    ledger = "the App reads the person's Telegram conversation, and what stands there starts nothing"
    ctx.equal(ledger, (value["sources"][0]["platform"], value["events"][0]["event_id"], app.bought() - bought,
                       o.rows("SELECT count(*) FROM executions WHERE source=?", heard)), ("telegram", heard, 2, [(0,)]))
    ctx.witness(ENTRIES + "test_app_reads_own_telegram_ledger_without_using_history_as_authorization", ledger)
    return reads


def works(ctx, app):
    """A Work begun in QQ stays the same Work when its person is merged: answered, cancelled and refused by entry."""
    o, two = app.o, app.person("Second")
    (a, me_a), (b, me_b) = app.pair(o.actor), app.pair(two)

    cancelled, event = app.work("keep the first Work")
    entry = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
    before = o.rows("SELECT * FROM work_nodes WHERE id=?", cancelled)
    offered, value = other_entries(ctx, app, a, o.actor)(dict(binding_id=o.user["assignment"]))
    own = "the App's Yuki reads the person's QQ conversation, and neither it nor its Work changes"
    ctx.equal(own, (offered, "ok" in value, value["events"][0]["event_id"], value["sources"][0]["conversation_id"],
                    o.rows("SELECT id FROM events WHERE entry_id=?", entry), o.rows("SELECT * FROM work_nodes WHERE id=?", cancelled)),
              (True, False, event, entry, [(event,)], before))
    ctx.witness(ENTRIES + "test_app_model_reads_own_other_entry_without_rewriting_work", own)

    path = "/client/v1/works/" + cancelled
    stop = dict(request_id=key(), expected_revision=app.ok(path, a)["revision"])
    source, spent = app.source(cancelled), app.spent(cancelled)
    stopped = app.ok(path + "/cancel", a, stop)
    after = o.rows("SELECT * FROM work_nodes WHERE id=?", cancelled)
    answering, _ = app.work("ask the group's Work", GROUP)
    paused, _ = app.work("keep the third Work")
    accepted, first = app.says(a, "already accepted")
    app.answered(first["event_id"])
    given, url = dict(request_id=key(), text="original internal input"), "/client/v1/works/" + paused
    app.ok(url + "/inputs", a, given)
    app.rest(o.wire(app.model)[1])
    o.until(lambda: app.ok(url, a)["state"] == "waiting_user")
    app.merge(o.actor, two)

    bought = app.bought()
    replayed = "a cancel sent before the merge is answered again from the other device, and the Work is as it was left"
    ctx.equal(replayed, (app.ok(path + "/cancel", b, stop, me_a), o.rows("SELECT * FROM work_nodes WHERE id=?", cancelled),
                         app.source(cancelled), app.spent(cancelled), app.bought()),
              (dict(stopped, replay=True), after, source, spent, bought))
    ctx.witness(CLIENT + "test_original_work_cancel_receipt_remains_readable_in_source_scope", replayed)

    path, source, spent = "/client/v1/works/" + answering, app.source(answering), app.spent(answering)
    seen = "either device reads the group's Work, which waits for its user"
    ctx.equal(seen, [app.ok(path, device)["state"] for device in (a, b)], ["waiting_user", "waiting_user"])
    body = dict(request_id=key(), text="same person's answer")
    sent = app.ok(path + "/inputs", b, body, me_a)
    repeated, receipt = app.ok(path + "/inputs", a, body), app.ok("/client/v1/requests/" + body["request_id"], a)
    _, answer = o.wire(app.model)
    once = "the other device answers it, once, and the first one reads that answer"
    ctx.equal(once, (repeated["replay"], repeated["input_id"], receipt["result"]["input_id"]), (True, sent["input_id"], sent["input_id"]))
    kept = "the answered Work keeps its person, conversation, first run and what it had spent"
    ctx.equal(kept, (app.source(answering), [now >= then for now, then in zip(app.spent(answering), spent)]), (source, [True, True]))
    ctx.witness(CLIENT + "test_merged_person_can_resume_original_work_without_rewriting_source", seen, once, kept)
    app.rest(answer)
    o.until(lambda: app.ok(path, a)["state"] == "waiting_user")

    paused_entry(ctx, app, (a, me_a), (b, me_b), (accepted, first), (paused, given))


def warm(ctx, app):
    """Whoever a person becomes while the model is still answering, the Work it answers for is the one that was begun."""
    o = app.o
    for change in ("merge", "rename", "merge_disabled"):
        who, other = app.person("Asker by " + change), app.person("Other by " + change)
        device, _ = app.pair(who)
        before = app.bought()
        event = app.says(device, "complete this internal task")[1]["event_id"]
        reply(o.wire(app.model)[1], calls=[call("original-1", "manage_task", dict(action="start", goal="original internal task"))])
        _, answer = o.wire(app.model)
        (work,), = o.rows("SELECT w.id FROM work_nodes w JOIN executions x ON x.id=w.owner_execution WHERE x.source=?", event)
        source, spent, bought = app.source(work), app.spent(work), app.bought()
        paused = change == "merge_disabled"
        if change != "rename":
            app.merge(who, other)
            if paused:
                app.enabled(other, False)
        else:
            app.control("write", "person.rename", id=who, display_name="new independent name")
        reply(answer, calls=[call("original-2", "manage_task", dict(action="update", goal="original internal task") if paused else
                                  dict(action="finish", result="original internal task"))])
        o.until(lambda: o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status IN('completed','failed')", work))
        done = "a Work whose person changes while the model answers ends with that answer, and nothing is asked again: " + change
        ctx.equal(done, (o.rows("SELECT status,parent FROM work_nodes WHERE id=?", work), bought - before, app.bought()),
                  ([("failed" if paused else "completed", None)], 2, bought))
        kept = "it keeps its person and source, and has paid for no more requests: " + change
        ctx.equal(kept, (app.source(work), app.source(work)[0][0], app.spent(work)[0]), (source, who, spent[0]))
        ctx.witness(RUNTIME + "test_warm_work_retains_paid_request_source_and_budget[%s]" % change, done, kept)


def paused_entry(ctx, app, first, second, message, task):
    """The first App binding is paused: it takes nothing new, and what it took and the Work itself go on."""
    o, (a, me_a), (b, me_b), (accepted, said), (work, given) = app.o, first, second, message, task
    url, source, two = "/client/v1/works/" + work, app.source(work), me_b["person_id"]
    app.control("write", "binding.disable", id=me_a["binding_id"],
                expected_revision=app.control("read", "binding.get", id=me_a["binding_id"])["revision"])
    events, bought = o.rows("SELECT max(id) FROM events")[0][0], app.bought()
    known = "a paused entry is still read by both devices"
    ctx.equal(known, (app.ok("/client/v1/me", b, entry=me_a)["person_id"], app.http("/client/v1/me", a)[0],
                      app.ok("/client/v1/requests/" + accepted["request_id"], b, entry=me_a)["event_id"], app.http(url, b, entry=me_a)[0]),
              (two, 200, said["event_id"], 200))
    again = "a message and a Work input it took are answered again"
    ctx.equal(again, (app.ok("/client/v1/messages", b, accepted, me_a)["replay"], app.ok(url + "/inputs", b, given, me_a)["replay"]),
              (True, True))
    refused = "a new Work input and a new message through it are refused and leave nothing"
    new = [app.http(url + "/inputs", b, dict(request_id=key(), text="new input through disabled entry"), me_a)[0],
           app.http("/client/v1/messages", b, dict(request_id=key(), text="new platform message"), me_a)[0]]
    ctx.equal(refused, (new, o.rows("SELECT id FROM events WHERE id>?", events), app.bought()), ([401, 401], [], bought))
    app.ok(url + "/inputs", b, dict(request_id=key(), text="same Work through legal original entry"), me_b)
    _, answer = o.wire(app.model)
    through = "the same Work takes an input through the other entry and stays the same Work"
    inputs = o.rows("SELECT raw_actor,entry_id FROM events WHERE id>?", events)
    ctx.equal(through, (inputs, app.source(work)), ([(two, me_b["conversation_id"])], source))
    gone = app.http(url + "/cancel", b, dict(request_id=key(), expected_revision=app.ok(url, b)["revision"]), me_a)
    reply(answer, text="too late")
    late = app.http("/client/v1/messages", b, dict(request_id=key(), text="another platform message"), me_a)[0]
    ended = "the paused entry still cancels the Work, and still takes no message"
    ctx.equal(ended, (gone[0], gone[1].get("state"), late,
                      o.rows("SELECT count(*) FROM events WHERE id>? AND json_extract(envelope,'$.kind')='message'", events),
                      app.bought() - bought), (200, "cancelled", 401, [(0,)], 1))
    whole = "neither the device nor either person was touched"
    ctx.equal(whole, (o.rows("SELECT revoked FROM personal_devices WHERE id=?", a["device_id"]),
                      app.get(o.actor)["enabled"], app.get(two)["enabled"]), ([(None,)], True, True))
    ctx.witness(CLIENT + "test_disabled_app_does_not_revoke_device_person_or_original_work", known, again, refused, through, ended, whole)


def settings(ctx, app):
    """What an administrator set for one person follows them into a merge; the current person's own value wins."""
    o, one, two = app.o, app.person("Set apart"), app.person("Current")
    member, o.user = o.user, app.account("300", app.person("Administrator", admin=True))

    def said(line):
        done = o.rows("SELECT count(*) FROM chat_changes")[0][0]
        o.human("/ai admin " + line)
        return o.until(lambda: o.rows("SELECT id FROM chat_changes ORDER BY id DESC LIMIT 1")
                       if o.rows("SELECT count(*) FROM chat_changes")[0][0] > done else None)[0][0]

    said("config set reply.hard_max_messages 3 user " + one)
    said("config set reply.hard_max_messages 5 user " + two)
    only = said("config set memory.query_term_limit 7 user " + one)
    app.merge(one, two)
    stored = "SELECT key,scope_id,value FROM config_overrides WHERE scope='user' ORDER BY key"
    ctx.equal("a merged person's own setting is the current person's, and never over one of theirs", o.rows(stored),
              [("memory.query_term_limit", two, "7"), ("reply.hard_max_messages", two, "5")])
    said("config rollback %d" % only)
    ctx.equal("and it can still be taken back by the number of its change", o.rows(stored), [("reply.hard_max_messages", two, "5")])
    o.user = member


def together(ctx):
    """The scenes that share one store."""
    o = Owner(ctx, "person-nodes", 72)
    with Recorder() as model:
        o.config(model, binding=False)
        app = App(ctx, o, model)
        with o.svc.running():
            two_apps(ctx, app)
            changed_binding(ctx, app)
            settings(ctx, app)
            person_claims.run(ctx, app)
            works(ctx, app)
            warm(ctx, app)


def run(ctx):
    operator(ctx)
    # Each has a store, a Yuki and a model of its own and mostly waits for them, so they run side by side.
    with ThreadPoolExecutor(max_workers=5) as pool:
        for done in [pool.submit(together, ctx), pool.submit(person_material.run, ctx, App), pool.submit(person_forget.run, ctx, App),
                     pool.submit(person_notices.run, ctx, App), pool.submit(app_entries.run, ctx, App),
                     pool.submit(person_ingress.run, ctx), pool.submit(person_cold.run, ctx, App),
                     pool.submit(person_schedules.run, ctx), pool.submit(person_moves.run, ctx, App)]:
            done.result()
