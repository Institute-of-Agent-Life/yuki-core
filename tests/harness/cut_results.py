"""Results over the page budget as the model gets them: what is shown whole, what is begun, and what read_result goes on
with. Upstream runs these beside a fake provider; here each is a turn of the real owner with a loopback model."""

import json
import os
from contextlib import contextmanager

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

HISTORY = "tests/integration/test_result_preview_e2e.py::test_main_history_preview_resumes_at_first_unseen_event"
BOUNDS = ("tests/integration/test_result_receipt_boundaries.py::"
          "test_main_keeps_bounded_content_and_original_effect_at_result_boundaries")
DELIVERY = "tests/integration/test_tool_result_delivery_e2e.py::test_"
PAGE = "https://example.com/large"
SOURCE = ["sources", 0, "relevant_content"]


class Cut:
    def __init__(self, ctx, Manager):
        self.ctx, self.o, self.said = ctx, Owner(ctx, "cut-results", 63), 0
        self.model = None
        self.web, self.place = (Manager(self.o, ctx.working / ("cut-" + name)) for name in ("web", "place"))
        self.plugins = (self.web.config(ctx, ["webpage_read"], plugin="web-fetch")
                        + self.place.config(ctx, ["environment_status"], grants='["tool.call"]', plugin="place"))

    def configure(self):
        self.o.config(self.model, "root_tool_calls=96\n", binding=False)
        self.file = self.o.svc.data / "yuki.toml"
        text = self.file.read_text(encoding="utf-8").replace("root_slots=8\n", "root_slots=32\n") + self.plugins
        self.file.write_text(text, encoding="utf-8")

    @contextmanager
    def limits(self, **given):
        """The owner runs with these limits of a result."""
        names = {"characters": "AGENT_TOOL_RESULT_MAX_CHARACTERS", "tokens": "TOOLING_RESULT_TOKEN_BUDGET",
                 "items": "TOOLING_RESULT_ITEM_LIMIT", "stores": "TOOLING_RESULT_ARTIFACT_ENABLED"}
        for peer in (self.web, self.place):
            (peer.folder / "ready.json").unlink(missing_ok=True)
        with self.o.svc.running(environment={**os.environ, **{names[name]: str(value) for name, value in given.items()}}):
            self.o.until(lambda: all((peer.folder / "ready.json").is_file() for peer in (self.web, self.place)))
            yield

    def turn(self, respond, answers=None):
        """One private turn. `respond` gets the last result, None at first, and gives the next call or None; `answers` is
        the plugin's answer to a call it serves. The turn's event and each result as the model got it."""
        self.said += 1
        event, seen, result = self.o.human(f"请继续看第 {self.said} 份资料"), [], None
        _, q = self.o.wire(self.model)
        while step := respond(result):
            key = f"r{self.said}-{len(seen)}"
            reply(q, calls=[call(key, *step)])
            if answers and step[0] in answers:
                peer, data = answers[step[0]]
                peer.answer(peer.take(), data)
            body, q = self.o.wire(self.model)
            raw, = [m["content"] for m in body["messages"] if m.get("tool_call_id") == key]
            seen.append(raw)
            result = json.loads(raw)
        reply(q, "看完了")
        self.o.finished(event)
        return event, seen

    def pages(self, first, path, answers=None):
        """A result, then the stored value at `path` page by page from where the result says it goes on."""
        views, pieces = [], []

        def respond(view):
            if view is None:
                return first
            views.append(view)
            if len(views) == 1:
                if "artifact_handle" not in view:
                    return None
                return "read_result", next(more for more in view["read_more"] if more["path"] == path)
            pieces.append(view["value"])
            if "next_cursor" not in view:
                return None
            return "read_result", {"handle": views[0]["artifact_handle"], "path": path, "cursor": view["next_cursor"]}
        _, raw = self.turn(respond, answers)
        return views, pieces, [spaced(text) for text in raw]


def spaced(raw):
    """The size a budget is counted in: upstream's JSON has a space after each comma and colon."""
    return len(json.dumps(json.loads(raw), ensure_ascii=False))


def seed(c):
    """Eight messages of more than a thousand characters."""
    originals = []
    for n in range(8):
        text = f"preview-needle-{n} " + "原文\\\n" * 180 + f" tail-{n}"
        event = c.o.human(text)
        _, q = c.o.wire(c.model)
        reply(q, "好")
        c.o.finished(event)
        originals.append([event, text])
    return originals


def listed(ctx, c, originals):
    """Some of them are shown whole, and read_result goes on with the first that was not."""
    with c.limits(characters=7000):
        views, pages, sizes = c.pages(("read_chat", {"query": "preview-needle", "order": "oldest", "limit": 8}), ["events"])
    first = views[0]["data"]["events"]
    more = next(more for more in views[0]["read_more"] if more["path"] == ["events"])
    bounded = "a history over the budget shows its first messages whole and names the next one"
    ctx.equal(bounded, (views[0]["truncated"], 0 < len(first) < 8, more["cursor"], max(sizes) <= 7000),
              (True, True, str(len(first)), True))
    whole = "the pages after it give every other message once, in order and unchanged"
    ctx.equal(whole, [[row["event_id"], row["content"]] for row in first + sum(pages, [])], originals)
    ctx.witness(HISTORY + "[True]", bounded, whole)


def web(ctx, c):
    """A page of the web longer than a result: begun in sight, read to its end, and kept once."""
    def answered(text):
        return {"read_webpage": (c.web, {"sources": [{"title": "Original page", "url": PAGE, "relevant_content": text}],
                                         "partial_failure": False})}

    def kept():
        return c.o.rows("SELECT a.body FROM tool_artifacts a JOIN executions x ON x.id=a.execution ORDER BY x.rowid DESC LIMIT 1")

    text = "正文开头 " + "网页资料ß😀" * 1500 + " WEB_SOURCE_TAIL"
    with c.limits(characters=4096):
        views, pages, sizes = c.pages(("read_webpage", {"url": PAGE}), SOURCE, answered(text))
        view = views[0]
        shown = view["preview"]["value"]["relevant_content"]
        begun = "a source too long for the list is begun at its own path, and read_result goes on where it stops"
        ctx.equal(begun, (view["data"]["sources"], view["preview"]["path"], 0 < len(shown) and text.startswith(shown),
                          next(more for more in view["read_more"] if more["path"] == SOURCE)),
                  ([], ["sources", 0], True, {"handle": view["artifact_handle"], "path": SOURCE, "cursor": str(len(shown))}))
        joined = "the beginning and the pages after it are the whole source, each within the budget"
        ctx.equal(joined, (shown + "".join(pages) == text, max(sizes) <= 4096), (True, True))
        ctx.witness(DELIVERY + "oversized_first_web_source_exposes_body_and_exact_continuation", begun, joined)

        short = "完整研究正文 " * 200 + "WEB_BODY_TAIL"
        _, raw = c.turn(lambda view: ("read_webpage", {"url": PAGE}) if view is None else None, answered(short))
        ctx.equal("a short page is shown whole, and kept as it was shown",
                  (json.loads(raw[0])["sources"][0]["relevant_content"] == short, "truncated" in json.loads(raw[0]),
                   json.loads(kept()[0][0]) == json.loads(raw[0])), (True, False, True))

    for characters, tokens, length in ((1024, 2048, 15000), (20000, 1024, 10000)):
        text, handle, pieces, sums = ('原文ß😀"\\\n' * (length // 7 + 1))[:length] + "UNICODE_TAIL", [], [], []

        def respond(view, handle=handle, pieces=pieces, sums=sums):
            if view is None:
                return "read_webpage", {"url": PAGE}
            if not handle:
                handle.append(view["artifact_handle"])
                return "read_result", {"handle": handle[0], "path": SOURCE, "cursor": "0"}
            pieces.append(view["value"])
            if "next_cursor" not in view:
                return None
            sums.append((view["next_cursor"], str(sum(map(len, pieces)))))
            return "read_result", {"handle": handle[0], "path": SOURCE, "cursor": view["next_cursor"]}
        with c.limits(characters=characters, tokens=tokens):
            event, raw = c.turn(respond, answered(text))
        name = f"a token budget of {tokens} rules over {characters} characters, and its pages give the exact text"
        ctx.equal(name, ("".join(pieces) == text, max(map(spaced, raw)) <= tokens * 4, all(a == b for a, b in sums), c.o.rows(
            "SELECT count(*) FROM tool_artifacts a JOIN executions x ON x.id=a.execution WHERE x.source=?", event)),
                  (True, True, True, [(1,)]))
        ctx.witness(f"{DELIVERY}public_reader_uses_effective_budget_and_exact_unicode_continuation"
                    f"[{characters}-{tokens}-{length}-None]", name)


def facts_seed(c):
    """Four memories of the person who asks, one of them longer than a small result."""
    texts = {"first": "observatory " + "记忆正文" * 300,
             **{f"more-{n}": f"observatory {n} " + "完整尾项" * 300 + f" MEMORY_TAIL_{n}" for n in range(2)},
             "single": "original telescope " + "完整记忆ß😀" * 1000 + " SINGLE_MEMORY_TAIL"}
    event = c.o.human("请记下我说的这几件事")
    _, q = c.o.wire(c.model)
    execution, = c.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
    numbers = {}
    for key, text in texts.items():
        fact = c.o.op("memory", "edit", execution, c.o.actor, "cut-" + key, json.dumps({
            "action": "add", "subject": {"kind": "person", "person": c.o.actor}, "fact_key": "cut:" + key, "body": text,
            "evidence": [{"kind": "event", "id": event, "quote": "请记下我说的这几件事"}]}, ensure_ascii=False))["fact"]
        numbers[key] = c.o.rows("SELECT number FROM memory_facts WHERE id=?", fact)[0][0]
    reply(q, "记下了")
    c.o.finished(event)
    return texts, numbers


def facts(ctx, c, texts, numbers):
    """Every memory found is read whole, however few fit."""
    wanted = {numbers[key]: text for key, text in texts.items() if key != "single"}
    for characters, tokens in ((1024, 2048), (20000, 1024)):
        with c.limits(characters=characters, tokens=tokens):
            views, pages, sizes = c.pages(("search_memory", {"query": "observatory", "limit": 100}), ["memories"])
        first = views[0].get("data", views[0])["memories"]
        name = f"every memory a search found is read whole with a token budget of {tokens}"
        ctx.equal(name, ({row["fact_id"]: row["content"] for row in first + sum(pages, [])}, len(first + sum(pages, [])),
                         max(sizes) <= tokens * 4), (wanted, 3, True))
        ctx.check(f"at {tokens} tokens the search is cut only where it does not fit", ("artifact_handle" in views[0]) == (tokens == 1024))
    with c.limits(characters=1024, tokens=1024):
        path = ["memories", 0, "content"]
        views, pages, sizes = c.pages(("search_memory", {"fact_id": numbers["single"]}), path)
    shown = views[0]["preview"]["value"]["content"]
    more = next(more for more in views[0]["read_more"] if more["path"] == path)
    begun = "one memory longer than a result is begun at its own path"
    ctx.equal(begun, (views[0]["truncated"], views[0]["preview"]["path"], more["cursor"]),
              (True, ["memories", 0], str(len(shown))))
    joined = "its beginning and the pages after it are the whole memory"
    ctx.equal(joined, (shown + "".join(pages) == texts["single"], max(sizes) <= 4096), (True, True))
    ctx.witness(DELIVERY + "oversized_memory_fact_continues_from_its_actual_preview", begun, joined)


def boundary(ctx, c, case, data, follow=None):
    """One plugin result at a boundary: what is shown of it, and that it ran once and is kept whole."""
    def respond(view):
        return ("get_environment", {}) if view is None else follow(view) if follow and "read_more" in view else None
    event, raw = c.turn(respond, {"get_environment": (c.place, data)})
    kept = c.o.rows("SELECT o.state,o.result FROM operations o JOIN executions x ON x.id=o.namespace"
                    " WHERE x.source=? AND o.action='external' AND o.target='get_environment'", event)
    once = f"{case}: the call ran once, and its receipt keeps the whole result"
    ctx.equal(once, ([state for state, _ in kept], json.loads(kept[0][1]).get("data"), spaced(raw[0]) <= 1200),
              (["confirmed"], data, True))
    stored = c.o.rows("SELECT count(*) FROM tool_artifacts a JOIN executions x ON x.id=a.execution WHERE x.source=?", event)[0][0]
    return once, [json.loads(text) for text in raw], stored


def boundaries(ctx, c):
    effect = {"content": "KNOWN-CAPACITY-BODY " + "x" * 4000, "operation_id": "original-boundary-effect", "status": "succeeded"}

    def known(view, stored):
        return ("KNOWN-CAPACITY-BODY" in json.dumps(view), view["truncated"], view["operation_id"], "mutation_committed" in view,
                "artifact_handle" in view, stored)
    expected = (True, True, "original-boundary-effect", False, False, 0)
    with c.limits(characters=1200):
        body = ["1", 0, "body"]
        once, (view, page), _ = boundary(ctx, c, "json key", {"1": [{"body": "x" * 4000}]}, lambda view: (
            "read_result", next(more for more in view["read_more"] if more["path"] == body)))
        name = "a value under a key that is a number is begun and read on by that key"
        ctx.equal(name, (view["preview"]["path"], bool(view["preview"]["value"]["body"]), page["path"], set(page["value"])),
                  (["1", 0], True, body, {"x"}))
        ctx.witness(BOUNDS + "[json_key]", once, name)
    with c.limits(characters=1200, items=1):
        once, (view,), _ = boundary(ctx, c, "nested item limit", {"result": [{"rows": [1, 2, 3]}]})
        name = "an entry with more items than the limit is not in the list, and is begun beside it"
        ctx.equal(name, (view["truncated"], view["data"], view["preview"]["path"],
                         any(more["path"][:2] == ["result", 0] for more in view["read_more"])),
                  (True, {"result": []}, ["result", 0], True))
        ctx.witness(BOUNDS + "[nested_item_limit]", once, name)
    with c.limits(characters=1200, stores="false"):
        once, (view,), stored = boundary(ctx, c, "disabled", effect)
        name = "with results not stored a cut one still shows its facts, and offers no handle"
        ctx.equal(name, known(view, stored), expected)
        ctx.witness(BOUNDS + "[disabled]", once, name)
    c.file.write_text(c.file.read_text(encoding="utf-8").replace("root_slots=32\n", "root_slots=32\nresult_storage_bytes=0\n"),
                      encoding="utf-8")
    with c.limits(characters=1200):
        once, (view,), stored = boundary(ctx, c, "capacity", effect)
        name = "with no room to store it a cut result says so beside its facts"
        ctx.equal(name, (*known(view, stored), view["artifact_error"]), (*expected, "tool_artifact_capacity"))
        ctx.witness(BOUNDS + "[capacity]", once, name)


def configured(ctx, c):
    """The two budgets as an administrator sets them: any size above nothing, and nothing else."""
    size, tokens = "agent.tool_result_max_characters", "tooling.result_token_budget"
    c.o.op("person", "set-admin", c.o.actor, "true")

    def now(key):
        return [value for value, in c.o.rows("SELECT value FROM config_overrides WHERE scope='global' AND key=?", key)]

    def pages():
        event, _ = c.turn(lambda view: None)
        return c.o.rows("SELECT v.page_budget FROM execution_tool_views v JOIN executions x ON x.id=v.execution WHERE x.source=?", event)
    with c.limits():
        unset, taken = pages(), []
        for value in ("32000", "1", "64001"):
            c.o.human(f"/ai admin config set {size} {value}")
            taken.append(c.o.until(lambda value=value: now(size) == [value]))
        for key in (size, tokens):
            for value in (0, -1):
                c.o.human(f"/ai admin config set {key} {value}")
        c.o.human("/ai admin config set reply.hard_max_messages 3")
        c.o.until(lambda: now("reply.hard_max_messages") == ["3"])
        name = "a budget may be any size above nothing, 64000 characters unset, and a refused one changes neither"
        ctx.equal(name, (unset, taken, now(size), now(tokens), pages()), ([(64000,)], [True] * 3, ["64001"], [], [(64001,)]))
        ctx.witness(DELIVERY + "budget_configuration_owner_keeps_valid_overrides", name)


def refused(ctx, c):
    """Calls that never run: names of an earlier tool table, and arguments a declared tool does not take."""
    def receipts(event):
        return {call_id: (json.loads(paired) if paired else None, state, target) for call_id, paired, state, target in c.o.rows(
            "SELECT i.call_id,i.paired_receipt,o.state,o.target FROM model_tool_intents i JOIN executions x ON x.id=i.execution"
            " JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE x.source=? ORDER BY i.rowid", event)}
    old = {"old-task": ("task_control", {"action": "accept", "goal": "旧名接纳"}), "old-terminal": ("terminal_exec", {"command": "true"}),
           "old-history": ("query_chat_history", {"view": "recent"}),
           "old-memory": ("memory_change", {"operation": "create", "new_content": "x"}), "old-clock": ("time_get_current", {})}
    event = c.o.human("用旧名字试一下")
    _, q = c.o.wire(c.model)
    facts_before = c.o.rows("SELECT count(*) FROM memory_facts")
    reply(q, calls=[call(key, *made) for key, made in old.items()])
    _, q = c.o.wire(c.model)
    reply(q, calls=[call("new-note", "set_short_note", {"slot": 1, "text": "新名"})])
    _, q = c.o.wire(c.model)
    reply(q, "done")
    c.o.finished(event)
    seen = receipts(event)
    unknown = "a call by an old name is told there is no tool of that name"
    ctx.equal(unknown, {key: (seen[key][0]["ok"], seen[key][0]["error"], name in seen[key][0]["message"], seen[key][1])
                        for key, (name, _) in old.items()}, dict.fromkeys(old, (False, "tool_not_declared", True, "failed")))
    nothing = "nothing ran for one under a newer name, and the note by its present name is the plain data"
    ctx.equal(nothing, ({target for _, _, target in seen.values()} & {"manage_task", "run_command", "read_chat", "save_memory"},
                        c.o.rows("SELECT count(*) FROM memory_facts"), seen["new-note"][0]),
              (set(), facts_before, {"slot": 1, "text": "新名"}))
    ctx.witness("tests/integration/test_tool_surface_cutover_e2e.py::test_old_name_calls_are_refused_and_never_dispatched",
                unknown, nothing)

    bad = {"bad-get": ("get_tasks", {"limit": 0}, "参数 limit：不能小于 1"),
           "bad-manage": ("manage_task", {"action": "complete"}, "参数 action：只能取 "),
           "bad-wait": ("wait", {"for": [{"message": False}]}, "参数 for[0]："),
           "bad-plugin": ("wait", {"for": [{"plugin_event": {"plugin_id": "p", "event_type": "e" * 129}}]}, "参数 for[0]："),
           "bad-start": ("start_subtask", {"context": "no goal"}, "缺少必填参数 goal"),
           "bad-message": ("message_task", {"text": "hi", "ask": "yes"}, "参数 ask：类型应为 boolean"),
           "bad-json": ("manage_task", None, "参数必须是 JSON 对象。")}
    event = c.o.human("先立个任务")
    _, q = c.o.wire(c.model)
    reply(q, calls=[call("start", "manage_task", {"action": "start", "goal": "原来的目标"})])
    _, q = c.o.wire(c.model)
    work, = c.o.rows("SELECT id FROM work_nodes WHERE goal='原来的目标'")[0]
    spent = "SELECT b.used_calls FROM root_tool_budgets b JOIN work_nodes w ON w.budget=b.root WHERE w.id=?"
    before = c.o.rows(spent, work)
    calls = [call(key, name, args) for key, (name, args, _) in bad.items()]
    calls[-1]["function"]["arguments"] = "not json"
    reply(q, calls=[*calls, call("update", "manage_task", {"action": "update", "goal": "新的目标"}),
                    call("finish", "manage_task", {"action": "finish", "result": "完成"})])
    c.o.until(lambda: c.o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", work))
    c.o.until(lambda: all(paired for paired, _, _ in receipts(event).values()))
    seen = receipts(event)
    told = "arguments a control does not take are refused by its schema, with one sentence that names the parameter"
    ctx.equal(told, {key: (sorted(seen[key][0]), seen[key][0]["executed"], seen[key][0]["error"], seen[key][0]["message"].startswith(says))
                     for key, (_, _, says) in bad.items()},
              dict.fromkeys(bad, (["error", "executed", "message", "ok"], False, "tool_input_validation_failed", True)))
    ran = "the good calls of the same answer ran in their order, and the refused ones changed and cost nothing"
    ctx.equal(ran, (list(seen)[1:], seen["update"][0]["status"], seen["finish"][1],
                    c.o.rows("SELECT goal FROM work_nodes WHERE id=?", work), c.o.rows(spent, work),
                    c.o.rows("SELECT count(*) FROM work_nodes WHERE parent=?", work), c.o.rows("SELECT count(*) FROM work_waits WHERE work=?", work)),
              ([*bad, "update", "finish"], "running", "confirmed", [("新的目标",)], before, [(0,)], [(0,)]))
    ctx.witness("tests/integration/test_control_call_schema_e2e.py::"
                "test_invalid_arguments_for_each_control_are_refused_by_the_frozen_schema", told, ran)


def exercise(ctx, Manager):
    c = Cut(ctx, Manager)
    with Recorder() as c.model:
        c.configure()
        with c.limits():
            seeded = seed(c)
            texts = facts_seed(c)
            refused(ctx, c)
        listed(ctx, c, seeded)
        web(ctx, c)
        facts(ctx, c, *texts)
        boundaries(ctx, c)
        configured(ctx, c)
    return {"turns": c.said}
