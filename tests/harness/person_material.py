"""What people have when two of them become one: facts, a plugin's values, settings, and updates offered to their
computers, as the original's own tests have it."""
import json
import sys
from contextlib import contextmanager

from tests.harness.compact import Owner, call, reply
from tests.harness.json_file import read_json
from tests.harness.person_claims import key, typed
from tests.peers.chat.recorder import Recorder

MATERIAL = "tests/unit/test_person_material_consistency.py::"
PLUGINS = "tests/unit/test_person_plugin_merge.py::"
IDENTITY = "tests/unit/test_person_identity.py::"
UPDATES = "tests/integration/test_managed_updates_e2e.py::"
PLUGIN, STORE = "people.fixture", "people.store"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
SECRET, BODY = "secret-that-must-never-reach-audit", "PRIVATE PROFILE BODY"
ROLLBACK = "test_rollback_requires_original_configuration_row_not_equal_value_version"


def archived(o, person):
    """What a merge dropped of this person, as it is kept."""
    return [json.loads(value) for value, in o.rows(
        "SELECT value FROM core_meta WHERE key LIKE 'person-merge:%' AND json_extract(value,'$.person_id')=?", person)]


def facts(ctx, app):
    """Two people remember something under the same key; one of them is paused and merged into the other."""
    o, source, target = app.o, app.person("Remembered"), app.person("Remembering")
    texts = {source: "source independent fact", target: "target independent fact"}
    for number, (who, text) in enumerate(texts.items()):
        typed(o, app.account("7300%d" % number, who), "/ai memory add " + text)
    stored = o.until(lambda: (lambda found: found if len(found) == 2 else None)(o.rows(
        "SELECT f.person,f.number,f.fact_key,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id"
        " AND v.revision=f.revision WHERE f.status='active' ORDER BY f.number")))
    device, _ = app.pair(target)
    app.enabled(source, False)
    app.merge(source, target)
    path = "/client/v1/memory/facts"
    both = "two facts under one key both stay, and the person that the two became reads both, the paused one's too"
    listed = app.ok(path + "?about=me", device)["items"]
    ctx.equal(both, (len({name for _, _, name, _ in stored}), {person: text for person, _, _, text in stored},
                     {item["fact_id"]: item["text"] for item in listed}),
              (1, texts, {number: text for _, number, _, text in stored}))
    numbers = {person: number for person, number, _, _ in stored}
    old = app.ok("%s/%d" % (path, numbers[source]), device)
    changed = "only source fact explicitly corrected"
    app.ok("%s/%d/corrections" % (path, numbers[source]), device,
           dict(request_id=key(), action="correct", expected_revision=old["revision"], text=changed))
    versions = "SELECT f.person,f.status,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id WHERE f.number=? ORDER BY v.revision"
    corrected = "one of them is corrected by its number: its old text stays behind it as an earlier version, and it stays whose it was"
    ctx.equal(corrected, o.rows(versions, numbers[source]), [(source, "active", texts[source]), (source, "active", changed)])
    other = "the other one is as it was"
    ctx.equal(other, o.rows(versions, numbers[target]), [(target, "active", texts[target])])
    ctx.witness(MATERIAL + "test_merge_memory_duplicate_keys_remain_independent_and_fact_id_is_editable[False]", both, corrected, other)


class Values:
    """A plugin's values for one person, read and saved as an operator does."""

    def __init__(self, app):
        self.app = app

    def read(self, who):
        return self.app.control("read", "plugin.configuration.read", plugin_id=PLUGIN, scope_type="user", owner_id=who)

    def body(self, who, revision, values):
        return dict(plugin_id=PLUGIN, scope_type="user", owner_id=who, expected_revision=revision, request_id=key(),
                    values={"api_key": dict(action="clear"), **values})

    def save(self, who, revision=None, **values):
        return self.app.control("write", "plugin.configuration.save",
                                **self.body(who, self.read(who)["revision"] if revision is None else revision, values))

    def refused(self, who, revision, **values):
        return self.app.o.svc.command("operator", "control", "write", "plugin.configuration.save",
                                      json.dumps(self.body(who, revision, values)), accepted=False, name="a stale save is refused")


def own(ctx, app):
    """What Yuki keeps about herself for one person alone, in two private conversations whose people become one."""
    o, source = app.o, app.person("Confidant paused")
    target = app.person("Confidant", admin=True)
    texts = {source: "source independent fact of Yuki's", target: "target independent fact of Yuki's"}
    accounts = {who: app.account("7310%d" % number, who) for number, who in enumerate(texts)}
    homes = {}
    for who, text in texts.items():
        event = app.hears(accounts[who], o.bot, "remember this about yourself, for me alone")["event"]
        homes[who] = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
        reply(o.wire(app.model)[1], calls=[call("own", "save_memory", {"content": text, "target": {"self": True}})])
        app.answered(event)
    current = ("SELECT f.visibility_entry,f.number,f.fact_key,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id"
               " AND v.revision=f.revision WHERE f.kind='self' AND f.status='active' ORDER BY f.number")
    stored = o.rows(current)
    device, _ = app.pair(target)
    app.enabled(source, False)
    app.merge(source, target)
    listed = app.ok("/client/v1/memory/facts?about=self", device)["items"]
    both = "two private facts of Yuki's under one key both stay, and the person that the two became reads both"
    ctx.equal(both, (len({name for _, _, name, _ in stored}), {home: text for home, _, _, text in stored},
                     {item["fact_id"]: item["text"] for item in listed}),
              (1, {homes[who]: text for who, text in texts.items()}, {number: text for _, number, _, text in stored}))
    numbers = {home: number for home, number, _, _ in stored}
    changed = "only source fact explicitly corrected"
    typed(o, accounts[target], "/ai admin memory correct %d %s" % (numbers[homes[source]], changed))
    versions = ("SELECT f.visibility_entry,f.status,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id"
                " WHERE f.number=? ORDER BY v.revision")
    corrected = "one of them is corrected by its number: its old text stays behind it, and it stays for the one it was kept for"
    ctx.equal(corrected, o.rows(versions, numbers[homes[source]]),
              [(homes[source], "active", texts[source]), (homes[source], "active", changed)])
    other = "the other private fact is as it was"
    ctx.equal(other, o.rows(versions, numbers[homes[target]]), [(homes[target], "active", texts[target])])
    ctx.witness(MATERIAL + "test_merge_memory_duplicate_keys_remain_independent_and_fact_id_is_editable[True]", both, corrected, other)


def plugin(ctx, app):
    """The current person's own values for a plugin win whole; without any, the merged person's come along."""
    o, v = app.o, Values(app)
    source, target = app.person("Configured"), app.person("Configuring")
    v.save(source, source_key="source-only", conflict="source-history")
    v.save(target, conflict="target-effective")
    app.merge(source, target)
    seen = v.read(source)
    whole = "both names read the current person's values, whole: a field that only the merged person had is not filled in"
    ctx.equal(whole, (seen, seen["owner_id"], {name: seen["values"][name] for name in ("source_key", "conflict")}),
              (v.read(target), target, dict(source_key="", conflict="target-effective")))
    v.save(source)
    app.merge(source, target)
    gone = "values taken back stay away: nothing of the merged person returns, by another merge either"
    ctx.equal(gone, v.read(target)["values"]["conflict"], "")
    v.save(source, source_key="explicit-new-value", conflict="new-current-value")
    new = "new values saved under the merged person's name are the current person's"
    ctx.equal(new, {name: v.read(target)["values"][name] for name in ("source_key", "conflict")},
              dict(source_key="explicit-new-value", conflict="new-current-value"))
    dropped = "what the merge dropped is on record once, and no longer among the values"
    ctx.equal(dropped, ([item["discarded_configurations"] for item in archived(o, source)], o.rows(
        "SELECT count(*) FROM core_meta WHERE key LIKE 'plugin-config-values:%' AND instr(value,'source-history')")),
              ([[dict(plugin_id=PLUGIN, values=dict(source_key="source-only", conflict="source-history"))]], [(0,)]))
    ctx.witness(PLUGINS + "test_plugin_config_merge_retains_effective_rows_and_never_falls_back", whole, gone, new, dropped)

    source, target = app.person("Moved"), app.person("Taking")
    v.save(source, value="before merge")
    document = v.read(source)
    app.merge(source, target)
    same = "values that move with their person keep their revision"
    ctx.equal(same, (v.read(source)["revision"], v.read(target)["values"]["value"]), (document["revision"], "before merge"))
    v.save(source, document["revision"], value="legal move")
    legal = "whoever had them open before the merge still saves, and the current person has the result"
    moved = v.read(target)
    ctx.equal(legal, moved["values"]["value"], "legal move")
    v.save(target)
    v.save(target, value="new row")
    stale = "values deleted and written anew have another revision, and a save over the old one changes nothing"
    refusal = v.refused(source, moved["revision"], value="stale overwrite")
    ctx.equal(stale, ("version_conflict" in refusal, v.read(target)["values"]["value"]), (True, "new row"))
    ctx.witness(MATERIAL + "test_original_config_revision_survives_owner_move_and_new_row_never_reuses_id", same, legal, stale)

    source, target, foreign = app.person("Private"), app.person("Keeping"), app.person("Unrelated")
    v.save(source, api_key=dict(action="replace", value=SECRET), profile=dict(label=BODY, password="nested-secret"))
    v.save(target, profile="current explicit object")
    app.merge(source, target)
    raw = json.dumps(archived(o, source))
    redacted = "the record of what a merge dropped has the values and none of the secrets, at any depth"
    ctx.equal(redacted, [word in raw for word in (BODY, SECRET, "nested-secret")], [True, False, False])
    o.op("privacy", "forget", "material-owner", target, name="the current person is forgotten")
    left = [value for value, in o.rows("SELECT value FROM core_meta WHERE key LIKE 'person-merge:%' AND json_extract(value,'$.erased')")]
    forgotten = "forgetting the person leaves that a merge dropped something, and neither what nor whose"
    ctx.equal(forgotten, ([json.loads(value) for value in left], any(who in value for value in left for who in (source, target)),
                          o.rows("SELECT count(*) FROM core_meta WHERE instr(value,?)", BODY)),
              ([dict(erased=True, discarded=1)], False, [(0,)]))
    people = "the two people are gone and nobody else is"
    ctx.equal(people, [o.rows("SELECT count(*) FROM forgotten_people WHERE person=?", who)[0][0] for who in (source, target, foreign)],
              [1, 1, 0])
    ctx.witness(MATERIAL + "test_merge_archived_config_is_redacted_and_person_forget_removes_its_content", redacted, forgotten, people)


def settings(ctx, app):
    """A setting both have is the current person's, one only the merged person had moves, one taken back is the default."""
    o, one, two = app.o, app.person("Set before"), app.person("Set now")
    boss = app.account("73100", app.person("Material administrator", admin=True))
    limit, terms = "reply.hard_max_messages", "memory.query_term_limit"

    def config(line):
        return typed(o, boss, "/ai admin config " + line)

    def value(name, who):
        return config("get %s user %s" % (name, who)).split("\n")[0]

    default = value(limit, app.person("Nobody set anything for them"))
    for name, number, who in ((limit, 3, one), (limit, 5, two), (terms, 7, one)):
        config("set %s %d user %s" % (name, number, who))
    app.merge(one, two)
    wins = "the current person's value wins under both names, and a value only the merged person had is theirs"
    ctx.equal(wins, [value(limit, one), value(limit, two), value(terms, one)],
              [limit + " = 5", limit + " = 5", terms + " = 7"])
    config("unset %s user %s" % (limit, one))
    app.merge(one, two)
    unset = "once it is taken back the default applies: the merged person's value never returns"
    ctx.equal(unset, (value(limit, one), default not in (limit + " = 3", limit + " = 5")), (default, True))
    kept = "the merged person's value is on record as dropped, and only that one"
    ctx.equal(kept, [item["discarded_configurations"] for item in archived(o, one)], [[dict(key=limit, value="3")]])
    ctx.witness(IDENTITY + "test_configuration_target_wins_unique_moves_and_unset_never_falls_back", wins, unset, kept)

    former, now = (app.person(name, admin=True) for name in ("Former administrator", "Present administrator"))
    accounts = app.account("73101", former), app.account("73102", now)
    done = typed(o, accounts[0], "/ai admin config set %s 6 user %s" % (limit, former))
    number = done.split("config rollback ")[1].split()[0]
    app.merge(former, now)
    merged = "a setting changed by a person who was merged is the current person's"
    ctx.equal(merged, value(limit, now), limit + " = 6")
    typed(o, accounts[1], "/ai admin config rollback " + number)
    back = "the current person takes back what they changed under their former name"
    ctx.equal(back, value(limit, now), default)
    ctx.witness(IDENTITY + "test_rollback_human_follows_merge_but_independent_operator_does_not[False]", merged, back)


def operators(ctx, app):
    """An operator is nobody's person: what they set for somebody follows a merge, and only the same operator takes it back."""
    o, name = app.o, "context.compact_trigger_tokens"
    default = app.control("read", "config.get", key=name)["value"]

    def now(who):
        return app.control("read", "config.get", key=name, scope_type="user", scope_id=who)["value"]

    def sets(who, principal=None):
        body = dict(principal_id=principal) if principal else {}
        return app.control("write", "config.set", key=name, value="70000", scope_type="user", scope_id=who, **body)["change_id"]

    def refused(change, **body):
        return o.svc.command("operator", "control", "write", "config.rollback", json.dumps(
            dict(change_id=change, request_id=key(), **body)), accepted=False, name="that change is not taken back")

    one, two = app.person("Set by an operator"), app.person("Since the merge")
    change = sets(one)
    app.merge(one, two)
    moved = "what an operator set for a person is the merged person's"
    ctx.equal(moved, (now(one), now(two), default == "70000"), ("70000", "70000", False))
    request = key()
    done = app.control("write", "config.rollback", change_id=change, request_id=request)
    back = "the operator takes it back, once, and the default applies"
    ctx.equal(back, (done["before"], done["after"], now(two), app.control("write", "config.rollback", change_id=change, request_id=request)),
              ("70000", None, default, done))
    ctx.witness(IDENTITY + ROLLBACK + "[False-False]", moved, back)

    one, two = app.person("Set by an operator, dropped"), app.person("Has the same value")
    change = sets(one)
    sets(two)
    app.merge(one, two)
    conflict = "an equal value of the current person's own is not what the operator set, and stays"
    ctx.equal(conflict, ("rollback_conflict" in refused(change), now(two)), (True, "70000"))
    ctx.witness(IDENTITY + ROLLBACK + "[True-False]", conflict)

    one, two = app.person("Set by one operator"), app.person("Asked for by another")
    first, second = key(), key()
    change = sets(one, first)
    app.merge(one, two)
    other = "another operator does not take it back, nor does the local one or a superuser in chat"
    boss = app.account("73200", app.person("Superuser beside operators", admin=True))
    said = typed(o, boss, "/ai admin config rollback %d" % change)
    ctx.equal(other, ("permission_denied" in refused(change, principal_id=second), "permission_denied" in refused(change),
                      "只能恢复当前管理员本人执行的配置修改" in said, now(two)), (True, True, True, "70000"))
    ctx.witness(IDENTITY + "test_rollback_human_follows_merge_but_independent_operator_does_not[True]", other)
    app.control("write", "config.rollback", change_id=change, principal_id=first)
    same = "the operator who set it does, whoever the person is by now"
    ctx.equal(same, now(two), default)
    ctx.witness(IDENTITY + "test_legacy_opaque_operator_rollback_uses_original_principal_exactly", same)
    kept = "a person's own change is not an operator's to take back"
    typed(o, boss, "/ai admin config set %s 71000 user %s" % (name, two))
    number = o.rows("SELECT max(id) FROM chat_changes")[0][0]
    ctx.equal(kept, ("permission_denied" in refused(number), now(two)), (True, "71000"))


def updates(ctx, app):
    """Who may choose an update for whose computer, and what is left when the offer or the right is gone."""
    o, owner, member = app.o, app.person("Update owner", admin=True), app.person("Update member")
    (host, _), (stranger, _) = app.pair(owner), app.pair(member)
    desktop = dict(id="desktop", scope="device", label="Desktop", current="1", available="2", detail="fixture", reference="release-2")
    offered = [dict(desktop, id="server", scope="deployment", label="Server"), desktop]

    def post(device, path, **body):
        return app.ok("/client/v1/updates/" + path, device, body)

    def inventory(who):
        return {row["id"]: row["token"] for row in o.op("personal", "update-inventory", who, name="updates are listed")["targets"]}

    def select(who, token, request=None):
        return o.op("personal", "approve-update", who, request or key(), token, "--ttl", 600, name="an update is chosen")

    def status(who):
        return o.rows("SELECT o.status FROM installation_selections s JOIN installation_operations o ON o.id=s.operation"
                      " WHERE s.person=? ORDER BY s.rowid", who)

    for device in (stranger, host):
        post(device, "sync", targets=offered)
    offers = inventory(owner)
    foreign = select(member, offers["desktop"])
    apart = "somebody who is no superuser is offered only their own computers' updates, and choosing another person's fails"
    ctx.equal(apart, (list(inventory(member)), sorted(offers), foreign["status"], status(member)),
              (["desktop"], ["desktop", "server"], "failed", [("failed",)]))
    server, application = select(owner, offers["server"]), select(owner, offers["desktop"])
    o.op("person", "set-admin", owner, "false", name="the owner is a superuser no longer")
    claimed = [post(host, "claim", operation_id=item["operation_id"])["claimed"] for item in (server, application)]
    recorded = post(host, "result", operation_id=application["operation_id"], status="failed", detail="cancelled")["recorded"]
    revoked = "a right taken away meanwhile fails the deployment's update, and the computer's own goes on and reports"
    ctx.equal(revoked, (claimed, recorded, status(owner)), ([False, True], True, [("failed",)] * 2))
    later = key()
    withdrawn = select(owner, offers["desktop"], later)
    pending = post(host, "sync", targets=[])["pending"]
    ended = "an offer withdrawn before it is taken up fails what was chosen, and there is nothing left to choose"
    ctx.equal(ended, (withdrawn["status"], pending, post(host, "claim", operation_id=withdrawn["operation_id"])["claimed"],
                      status(owner)[-1], select(owner, offers["desktop"], later)["status"], inventory(owner)),
              ("pending", [], False, ("failed",), "failed", {}))
    o.op("privacy", "forget", "update-member", member, name="the member is forgotten")
    clear = "a forgotten person's choices are gone and nobody else's"
    ctx.equal(clear, (status(member), o.rows("SELECT count(*) FROM installation_operations WHERE person=?", member), len(status(owner))),
              ([], [(0,)], 3))
    ctx.witness(UPDATES + "test_deployment_and_current_device_authority", apart, revoked, ended, clear)


class Store:
    """A running plugin that acts while somebody's command to it is under way, as that person."""

    def __init__(self, ctx, app):
        self.ctx, self.app, self.o, self.sent = ctx, app, app.o, 0
        self.folder = ctx.working / "person-material-plugin"
        self.folder.mkdir()
        self.people = {}
        for number, name in enumerate(("Paused source", "Its target", "Source", "Target", "Foreign")):
            who = app.person(name)
            self.people[name] = who, app.account("7350%d" % number, who)
        heard = [app.hears(account, self.o.bot, "hello", accept=False)["event"] for _, account in self.people.values()]
        heard.append(app.hears(account, self.o.bot, "hello all", accept=False, space=GROUP)["event"])
        self.entries = [self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0] for event in heard]

    def install(self, url):
        def toml(value):
            if isinstance(value, dict):
                return "{%s}" % ",".join("%s=%s" % (json.dumps(name), toml(part)) for name, part in value.items())
            if isinstance(value, list):
                return "[%s]" % ",".join(map(toml, value))
            return json.dumps(value)

        def low(field, bound):
            return dict(properties={field: dict(maximum=bound)})

        number = dict(type="integer", minimum=0)
        # What the original's model validator says, that the minimum is no greater than the maximum, for the bound used here.
        schema = dict(type="object", additionalProperties=False, properties=dict(
            favorite=dict(type="string"), minimum=dict(number, default=0, maximum=9), maximum=dict(number, default=10, maximum=10)),
            **{"if": low("maximum", 4), "then": low("minimum", 4)})
        declared = dict(
            id=STORE, namespace=STORE, program=sys.executable, commands=["/people"],
            args=[str(self.ctx.root / "tests/peers/aux-model/peer.py"), str(self.folder), str(self.ctx.root / "sdk/python")],
            grants=["command.invoke", "forget.owner", "llm.complete", "llm.result", "session.create", "session.append", "session.page",
                    "plugin.config.read", "plugin.config.write", "storage.private"],
            configuration=dict(schema=schema), sessions=dict(routes=["game"], background=False, context_profiles=["none"]),
            aux_routes=dict(game=dict(purposes=["game"], origins=["session", "call"], entries=self.entries, profile=dict(
                endpoint=url, protocol="chat", model="fixture", name="Game", merge_ms=0, root_slots=1, max_input_units=1000000,
                max_output=128))))
        with (self.o.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write("\n[[plugins]]\n" + "".join("%s=%s\n" % (name, toml(value)) for name, value in declared.items()))

    def ready(self):
        self.o.until((self.folder / "ready.json").exists)
        self.o.until(lambda: not self.o.rows("SELECT 1 FROM owner_erasures WHERE owner=? AND proof IS NULL", STORE))

    @contextmanager
    def during(self, name, group=None):
        """Somebody's command to the plugin, for as long as it runs: a function that asks the Host something meanwhile."""
        before, mine = set(self.folder.glob("call-*.json")), self.o.user
        self.o.user = self.people[name][1]
        self.o.human("/people go", group)
        self.o.user = mine
        found, = self.o.until(lambda: set(self.folder.glob("call-*.json")) - before)
        handle = read_json(found)["params"]["handle"]

        def ask(method, **params):
            self.sent += 1
            job = self.folder / ("job-%d.tmp" % self.sent)
            if method.startswith("session."):
                params["authority"] = dict(handle=handle)
            elif params.pop("own", False):
                params["handle"] = handle
            job.write_text(json.dumps(dict(method=method, params=params)), encoding="utf-8")
            job.replace(job.with_suffix(".json"))
            answer = self.folder / ("reply-job-%d.json" % self.sent)
            self.o.until(answer.exists)
            answer = read_json(answer)
            return answer.get("result", "denied")

        yield ask
        done = self.folder / ("finish-%s.tmp" % handle)
        done.write_text(json.dumps(dict(ok=True)), encoding="utf-8")
        done.replace(done.with_suffix(".json"))
        self.o.until(lambda: self.o.rows("SELECT 1 FROM host_calls WHERE handle=? AND state<>'dispatched'", handle))


def stored(ctx, app, s):
    """What a plugin keeps for a person, and the sessions it holds with them, stay theirs under who they become."""
    o, own, member = app.o, dict(namespace="owned", key="value"), dict(namespace="people", key="source")
    paused, taker, source, target, _ = (who for who, _ in s.people.values())
    opaque = dict(person_id=source, platform_account="1001", nested=[source])
    sessions = {None: key(), GROUP: key()}
    user = dict(scope_type="user", own=True)

    def item(row, whose, now, version, value, name):
        return row == dict(key=name, value=value, version=version, person=whose, current_person=now)

    def converse(ask, group, name, text):
        return ask("session.append", session=sessions[group], key=name, epoch=0, text=text)

    with s.during("Paused source") as ask:
        first = ask("storage.compare_and_set", **member, expected_version=0, value=dict(note="source material"), own=True)
        ctx.equal("a plugin keeps a value and a setting for the person whose command it answers",
                  (first, ask("plugin.config.set", key="favorite", value="old favorite", **user)),
                  (dict(refused=None, version=1), dict(refused=None)))
    for group in sessions:
        with s.during("Source", group) as ask:
            made = ask("session.create", session=sessions[group], key="create-%s" % bool(group), name="Original", instructions="Play.",
                       route="game", purpose="game", persistence="durable", context_profile="none")
            ctx.equal("a plugin begins a session with a person", (made["state"], converse(ask, group, "one", "original person input")["session"]),
                      ("active", sessions[group]))
            if group is None:
                ctx.equal("a plugin keeps one value of nobody's and one of this person's",
                          [ask("storage.compare_and_set", namespace="opaque", key="global", expected_version=0, value=opaque)["refused"],
                           ask("storage.compare_and_set", **own, expected_version=0, value=dict(source=source), own=True)["refused"],
                           ask("plugin.config.set", key="minimum", value=8, **user)["refused"]], [None] * 3)
    with s.during("Target") as ask:
        ctx.equal("the other person sets another field", ask("plugin.config.set", key="maximum", value=4, **user), dict(refused=None))
    app.enabled(paused, False)
    app.merge(paused, taker)
    app.merge(source, target)
    document = app.control("read", "plugin.configuration.read", plugin_id=STORE, scope_type="user", owner_id=source)

    with s.during("Its target") as ask:
        got, listed = ask("storage.get", **member)["item"], ask("storage.list", namespace="people")["items"]
        read = "a paused person's value stays under their name, as the value of who they are now"
        ctx.equal(read, (item(got, paused, taker, 1, dict(note="source material"), "source"), listed == [got]), (True, True))
        changed = ask("storage.compare_and_set", **member, expected_version=1, value=dict(note="edited material"), own=True)
        edited = "the current person replaces it, and it stays under the name it was written for"
        ctx.equal(edited, (changed, item(ask("storage.get", **member)["item"], paused, taker, 2, dict(note="edited material"), "source")),
                  (dict(refused=None, version=2), True))
        before = ask("plugin.config.get", key="favorite", scope_id=paused, **user)["value"]
        ask("plugin.config.set", key="favorite", value="new favorite", scope_id=paused, **user)
        both = "a setting is read and changed under either name"
        ctx.equal(both, (before, ask("plugin.config.get", key="favorite", **user)["value"]), ("old favorite", "new favorite"))
        ctx.equal("a setting of somebody else is outside the call, and so is any without one",
                  (ask("plugin.config.get", key="favorite", scope_id=target, **user), ask("plugin.config.get", key="favorite", scope_type="user")),
                  ("denied", "denied"))
        ctx.witness(MATERIAL + "test_disabled_source_material_is_readable_and_explicit_scope_matches", read, edited, both)

    with s.during("Target") as ask:
        updated = ask("storage.compare_and_set", **own, expected_version=1, value=dict(source=source, updated=True), own=True)
        same = "the person who was merged into takes over a value over its version, and it stays the other name's"
        ctx.equal(same, (updated, item(ask("storage.get", **own)["item"], source, target, 2, dict(source=source, updated=True), "value")),
                  (dict(refused=None, version=2), True))
        whole = "a merge takes one person's settings whole and never mixes the fields of two"
        ctx.equal(whole, (document["valid"], document["values"]), (True, dict(minimum=0, maximum=4)))
        field = "a plugin's write is held to its field's own rules, and not to what the fields have to be together"
        ctx.equal(field, [ask("plugin.config.set", key="minimum", value=value, **user)["refused"] for value in (11, 8)]
                  + [ask("plugin.config.get", key="minimum", **user)["value"]], ["invalid_value", None, 8])
        ctx.equal("a field the plugin did not declare is refused", ask("plugin.config.set", key="unknown", value=1, **user),
                  dict(refused="unknown_key"))
        ctx.witness(MATERIAL + "test_plugin_merge_selects_complete_object_and_sdk_preserves_field_metadata", whole, field)
    with s.during("Foreign") as ask:
        untouched = "a value of nobody's is as it was written, with every name in it"
        ctx.equal(untouched, item(ask("storage.get", namespace="opaque", key="global")["item"], None, None, 1, opaque, "global"), True)
        foreign = "somebody else does not replace a person's value"
        ctx.equal(foreign, (ask("storage.compare_and_set", **own, expected_version=2, value={}, own=True),
                            ask("storage.get", **own)["item"]["version"]), (dict(refused="owner_mismatch", version=2), 2))
        ctx.witness(PLUGINS + "test_person_owned_plugin_cas_accepts_same_human_without_rewriting_global_json", same, untouched, foreign)

    app.enabled(source, False)
    for group, kind in ((None, "user"), (GROUP, "group")):
        page = dict(session=sessions[group])
        with s.during("Foreign", group) as ask:
            apart = "somebody else reads nothing of a session with a person: " + kind
            ctx.equal(apart, ask("session.page", **page), "denied")
        with s.during("Target", group) as ask:
            seen = ask("session.page", **page)
            owner = "the current person goes on with a session begun under their other name, which it stays under: " + kind
            ctx.equal(owner, ([(m["sender"], m["text"]) for m in seen["items"]], seen["session"]["session"], o.rows(
                "SELECT scope_kind,person,space FROM plugin_sessions WHERE id=?", sessions[group])),
                      ([(source, "original person input")], sessions[group], [(kind, source, group)]))
            converse(ask, group, "two", "same human new input")
            each = "what either name said keeps its name: " + kind
            after = ask("session.page", **page)["items"]
            ctx.equal(each, (after[:1], [(m["sender"], m["text"]) for m in after[1:]]), (seen["items"], [(target, "same human new input")]))
        ctx.witness(PLUGINS + "test_original_plugin_session_accepts_current_same_human_but_not_foreign_actor[%s]" % kind, apart, owner, each)


def run(ctx, make):
    """`make` gives the App of an owner and a model."""
    o = Owner(ctx, "person-material", 72)
    fields = {name: dict(type="string", default="") for name in ("source_key", "conflict", "value")}
    schema = dict(type="object", additionalProperties=False,
                  properties={**fields, "profile": dict(default=""), "api_key": dict(type="string", writeOnly=True)})
    with (o.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
        config.write('\n[[plugins]]\nid="%s"\nnamespace="%s"\nprogram=%s\nargs=[]\nenabled=false\ngrants=["plugin.config.read"]\n'
                     '[plugins.configuration]\nsecret_fields=["api_key"]\n[plugins.configuration.schema]\n'
                     'type="object"\nadditionalProperties=false\n' % (PLUGIN, PLUGIN, json.dumps(sys.executable)))
        for name, field in schema["properties"].items():
            config.write("[plugins.configuration.schema.properties.%s]\n" % name
                         + "".join("%s=%s\n" % (part, json.dumps(value)) for part, value in field.items()))
    with Recorder() as model:
        o.config(model, binding=False)
        app = make(ctx, o, model)
        with o.svc.running():
            for scene in (facts, own, plugin, settings, operators, updates):
                scene(ctx, app)
            store = Store(ctx, app)
        store.install(model.url)
        with o.svc.running():
            store.ready()
            stored(ctx, app, store)
