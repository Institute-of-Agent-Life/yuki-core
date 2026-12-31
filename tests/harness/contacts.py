from tests.harness import outcome
import json, sqlite3, time, uuid
from contextlib import closing
from queue import Empty
from tests.harness.service import Service, previous_schema
from tests.peers.chat.recorder import Recorder


def run(ctx):
    legacy = Service(ctx, ctx.working / "legacy-spaces")
    previous_schema(ctx, legacy.data, 10)
    canonical = str(uuid.uuid4())
    with closing(sqlite3.connect(legacy.data / "core.sqlite")) as db:
        for raw in (canonical, canonical.upper()):
            db.execute(
                "INSERT INTO entries(id,scope,space) VALUES(?,'group',?)",
                (str(uuid.uuid4()), raw),
            )
        db.commit()
    legacy.command("migrate")
    with closing(sqlite3.connect(legacy.data / "core.sqlite")) as db:
        ctx.equal(
            "upgrade preserves an original canonical Space UUID through spelling aliases",
            db.execute("SELECT id FROM contact_spaces").fetchall(),
            [(canonical,)],
        )
    svc = Service(ctx, ctx.working / "real-contacts")
    svc.command("init", "--memory-mode", "lexical-only")

    def op(*args):
        return svc.command("operator", *map(str, args))

    def rows(sql, *vals):
        with closing(
            sqlite3.connect((svc.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)
        ) as db:
            return db.execute(sql, vals).fetchall()

    a, b, c, silent, crowd, lone = (str(uuid.uuid4()) for _ in range(6))
    with svc.running():
        for person, name in [(a, "same"), (b, "same"), (c, "private stranger")]:
            op("person", "create", person, "--name", name)
        op("person", "create", silent, "--name", "silent newcomer")
        op("account", "open", "qq", "contact", "203", 1, "--person", silent, "--start", 1)
        former = op("account", "open", "qq", "contact", "204", 1, "--person", c, "--start", 1)
        op("account", "transfer", former["assignment"], 2, 3, "--person", b)
        ended = op("account", "open", "qq", "contact", "205", 1, "--person", a, "--start", 1)
        op("account", "end", ended["assignment"], 2)
        aa = op(
            "account", "open", "qq", "contact", "200", 1, "--person", a, "--start", 1
        )
        bb = op(
            "account", "open", "qq", "contact", "201", 1, "--person", b, "--start", 1
        )
        cc = op(
            "account", "open", "qq", "contact", "202", 1, "--person", c, "--start", 1
        )
        alternate = op(
            "account", "open", "test", "contact", "301", 1, "--person", a, "--start", 1
        )
        bot = op("account", "open", "qq", "contact", "100", 1, "--start", 1)

        def record(account, key, space=None, text="observation", accept=False):
            f = {
                "source": key,
                "account": account["account"],
                "bot_stage": bot["assignment"],
                "kind": "message",
                "occurred": 10,
                "observed": 10,
                "segments": [{"type": "text", "text": text}],
            }
            if space:
                f["space"] = json.dumps(["qq", "contact", space])
            return op(
                "ingress", "record", json.dumps(f), *(["--accept"] if accept else [])
            )["event"]

        record(aa, "a-group", "700")
        record(bb, "b-group", "700")
        record(cc, "c-private")
        record(bb, "b-private")
        for person in (crowd, lone):
            op("person", "create", person, "--name", "twin")
        accounts = [op("account", "open", "qq", "contact", 918200000 + index, 1, "--person", crowd if index else lone,
                       "--start", 1) for index in range(34)]
        for account, key in zip(accounts, ("lone-group", "crowd-group")):
            record(account, key, "700")
    with Recorder() as model:
        with (svc.data / "yuki.toml").open("a") as f:
            f.write(
                f'\n[main]\nendpoint="{model.url}"\nbinding_endpoint="http://127.0.0.1:{model.server.server_port}/binding"\nmodel="contacts"\nname="Yuki"\nmerge_ms=1\nroot_slots=24\nroot_tool_calls=24\nmax_input_units=1000000\nmax_output=128\n'
            )
        with svc.running():
            event = record(aa, "current", text="current contacts", accept=True)
            raw, q = model.receive()
            wire = json.loads(raw)
            declared = {t["function"]["name"]: t["function"] for t in wire["tools"]}
            # Contract 41 folds find_conversations into find_contacts' conversation targets.
            ctx.equal(
                "normal Main declares find_contacts as contract 41 pins it",
                declared["find_contacts"],
                outcome.declaration("find_contacts"),
            )

            def turn_usage():
                return rows(
                    "SELECT e.state,t.diagnostic,r.reserved_requests,r.max_requests,"
                    "r.reserved_units,r.max_units,b.used_calls,b.max_calls "
                    "FROM executions e JOIN main_turns t ON t.execution=e.id "
                    "JOIN root_budgets r ON r.root=e.id JOIN root_tool_budgets b ON b.root=e.id "
                    "WHERE e.source=?", event,
                )

            def invoke_many(name, arguments):
                nonlocal q
                calls = [
                    {"id": str(uuid.uuid4()), "type": "function",
                     "function": {"name": name, "arguments": json.dumps(args)}}
                    for args in arguments
                ]
                message = {"role": "assistant", "content": None, "tool_calls": calls}
                q.put(({"choices": [{"message": message, "finish_reason": "tool_calls"}]}, 0))
                try:
                    wire, q = model.receive()
                except Empty as exc:
                    raise AssertionError(
                        f"no model continuation after {name} "
                        f"(state, diagnostic, requests/max, units/max, tools/max): {turn_usage()}"
                    ) from exc
                responses = {m["tool_call_id"]: m["content"] for m in json.loads(wire)["messages"]
                             if m.get("tool_call_id")}
                results = []
                for call in calls:
                    receipt = outcome.receipt(json.loads(responses[call["id"]]))
                    ctx.equal("normal paid " + name + " completed", receipt["state"], "confirmed")
                    results.append(receipt["result"])
                return results

            def invoke(name, args):
                return invoke_many(name, [args])[0]

            actor, = invoke("find_contacts", {"target": {"person_id": a}})["items"]
            ctx.equal(
                "a person_id target selects that person",
                actor["id"],
                a,
            )
            ctx.equal(
                "two transport bindings belong to one person",
                sorted(x["binding_id"] for x in actor["entries"]),
                sorted([aa["assignment"], alternate["assignment"]]),
            )
            upper, = invoke("find_contacts", {"target": {"person_id": a.upper()}})["items"]
            ctx.equal(
                "original UUID parsing is case-insensitive", upper["id"], a
            )
            first = invoke(
                "find_contacts", {"type": "person", "name": "same", "limit": 1}
            )
            second = invoke(
                "find_contacts",
                {
                    "type": "person",
                    "name": "same",
                    "limit": 1,
                    "cursor": first["next_cursor"],
                },
            )
            ctx.equal(
                "keyset pages canonical people instead of duplicate accounts",
                [first["items"][0]["id"], second["items"][0]["id"]],
                sorted([a, b]),
            )
            ctx.check(
                "duplicate display names remain explicit candidates",
                first["has_more"]
                and not second["has_more"]
                # The model payload drops null fields, so the last page carries no cursor.
                and second.get("next_cursor") is None,
            )
            twins, = invoke_many("find_contacts", [{"type": "person", "name": "twin"}])
            together = "two people of one name stay two, each with every account of theirs once"
            ctx.equal(together, {item["id"]: len({x["binding_id"] for x in item["entries"]}) for item in twins["items"]}
                      | {"listed": sum(len(item["entries"]) for item in twins["items"])},
                      {crowd: 33, lone: 1, "listed": 34})
            ctx.witness("tests/unit/test_social_source_keys.py::"
                        "test_contacts_page_people_instead_of_accounts_and_keep_exact_ambiguity", together)
            private_chats = rows("SELECT d.id,a.original_person FROM entries d JOIN assignments a ON a.id=d.actor_stage"
                                 " WHERE d.scope='private' ORDER BY d.id")
            # Each continuation reserves the full serialized context again. Group independent
            # reads under the same root budget, while keeping cursor and privacy probes sequential.
            private, group, matched = invoke_many("find_contacts", [
                {"target": {"binding_id": aa["assignment"]}},
                {"type": "group", "platform": "qq"},
                {"account": "201", "platform": "qq"},
            ])
            ctx.check(
                "private conversation discovery does not enumerate a peer's history",
                private["items"] and all(
                    x["id"] == a and x["conversations"]
                    and {c["conversation_id"] for c in x["conversations"] if c["scope"] == "private"}
                    == {entry for entry, person in private_chats if person == a}
                    for x in private["items"]),
            )
            ctx.equal(
                "one canonical group entry has a real observed binding",
                len(group["items"]),
                1,
            )
            group_id = group["items"][0]["id"]
            ctx.equal("an exact account disambiguates two people with the same name",
                      [row["id"] for row in matched["items"]], [b])
            misses = [
                ("20", "qq", "account matching never treats a prefix as a full account"),
                ("301", "qq", "the account and platform must match the same active binding"),
                ("205", "qq", "an ended assignment no longer identifies an owner"),
            ]
            pages = invoke_many("find_contacts", [
                {"account": number, "platform": platform} for number, platform, _ in misses
            ])
            for (_, _, reason), result in zip(misses, pages, strict=True):
                ctx.equal(reason, result["items"], [])
                ctx.check(reason + " explains an empty page", all(k in result["note"] for k in ("account", "name")))
            active = [("203", silent), ("204", b), ("202", c)]
            pages = invoke_many("find_contacts", [{"account": number} for number, _ in active])
            for (number, owner), page in zip(active, pages, strict=True):
                ctx.equal("only the active account owner is identified for " + number,
                          [(item["id"], item["type"]) for item in page["items"]], [(owner, "person")])
                ctx.check("no empty-page advice on match " + number, "note" not in page)
                # Upstream lists every original conversation of the owner (social/contacts.py, read_contacts).
                ctx.equal("an exact identifier lists its owner's own private chat and no other " + number,
                          [c["conversation_id"] for c in page["items"][0].get("conversations", []) if c["scope"] == "private"],
                          [entry for entry, person in private_chats if person == owner])
            by_name, exact_group = invoke_many("find_contacts", [
                {"name": "silent newcomer"},
                {"account": "700", "platform": "qq"},
            ])
            ctx.equal("name search does not resolve an unobserved speaker", by_name["items"], [])
            ctx.equal("a group number can match without a type hint",
                      [row["id"] for row in exact_group["items"]], [group_id])
            ctx.check(
                "original contact IDs are UUIDs independent of transport group strings",
                str(uuid.UUID(group_id)) == group_id,
            )
            history = invoke(
                "find_contacts",
                {"target": {"binding_id": group["items"][0]["entries"][0]["binding_id"]}},
            )
            ctx.check(
                "contact and historical conversation identify the same canonical group",
                history["items"]
                and all(
                    (x["type"], x["id"]) == ("group", group_id)
                    and x["conversations"]
                    and all((c["scope"], c["platform"]) == ("group", "qq") for c in x["conversations"])
                    for x in history["items"]
                ),
            )
            unseen, stranger = invoke_many("find_contacts", [
                {"name": "silent newcomer", "type": "person"},
                {"target": {"person_id": c}},
            ])
            ctx.equal(
                "unknown private subject remains outside original metadata scope",
                unseen["items"],
                [],
            )
            stranger, = stranger["items"]
            ctx.equal(
                "a person seen only in private is found by their ID, with that chat",
                (stranger["id"],
                 [x["conversation_id"] for x in stranger["conversations"] if x["scope"] == "private"]),
                (c, [entry for entry, person in private_chats if person == c]),
            )
            root = rows("SELECT id FROM executions WHERE source=?", event)[0][0]
            ctx.check(
                "directory publication retains actual scoped Person witnesses",
                bool(
                    rows(
                        "SELECT e.id FROM main_dependencies d JOIN events e ON e.id=d.event WHERE d.execution=? AND e.raw_actor=?",
                        root,
                        b,
                    )
                ),
            )
            q.put(
                (
                    {
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "done"},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                    0,
                )
            )
            end = time.monotonic() + 10
            while time.monotonic() < end:
                if rows(
                    "SELECT id FROM executions WHERE source=? AND state='completed'",
                    event,
                ):
                    break
                time.sleep(0.02)
            ctx.check(
                "actual paid directory turn terminates",
                bool(
                    rows(
                        "SELECT id FROM executions WHERE source=? AND state='completed'",
                        event,
                    )
                ),
            )
    return {
        "current_speaker": actor,
        "paged_people": [first, second],
        "private_conversations": private,
        "space_contacts": group,
        "space_conversations": history,
        "contract": 41,
    }
