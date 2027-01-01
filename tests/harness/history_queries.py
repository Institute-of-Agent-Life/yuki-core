"""Upstream's history queries, asked of messages a real owner admitted: pages, literal search, neighbours,
authors, receipts and scopes. Sends, new windows and long histories are rows written while the owner is stopped."""

import datetime
import sqlite3
from contextlib import closing

from tests.harness.history_ledger import DAY, EARLY, Ledger, ids, media, text

REPOSITORY = "tests/unit/test_history_query_repository.py::"
LITERAL = "tests/unit/test_history_literal_search.py::"
INDEX = "tests/unit/test_history_search_index.py::"
SOCIAL = "tests/integration/test_canonical_social_history.py::"
INTERFACES = "tests/integration/test_history_interfaces.py::"
SCOPE = "tests/integration/test_permanent_history_scope.py::"
AROUND = "tests/unit/test_event_id_history.py::"
GROUPS = {"scope": "group"}


def exercise(ctx):
    o = Ledger(ctx, "history-queries")
    with o.svc.running():
        bots = {"qq": o.account("8000"), "second": o.account("8002")}
        bot = bots["qq"]
        for scene in (pages, candidates, several, plain, sparse, neighbours, speech, metadata, edges, oldest, family,
                      continuation, literal, fields, excluded, conversations, transcripts, forgotten, merged,
                      disabled, transferred):
            scene(o, bot)
        entries(o, bots)
        switched(o, bots)
        stored = [scene(o, bots) for scene in (streamed, distant, around, tags, resets, anchors, deleted, paging, filtered)]
    for prepare, _ in stored:
        o.write(prepare)
    with o.svc.running():
        for _, ask in stored:
            ask()
    return {"events": o.rows("SELECT count(*) FROM events")[0][0]}


def opening(o, bot, group, said="hello", content=None, **fields):
    """A person, their first message in a group, and history as they read it."""
    who = o.person()
    event = o.say(who, said if content is None else content, bot, group, accept=True, **fields)
    return who, event, o.reader(who, event)


def pages(o, bot):
    who, first, read = opening(o, bot, 3001, "0")
    rows = [first]
    for i in range(1, 5):
        frame = o.frame(who, str(i), bot, 3001)
        rows.append(o.record({**frame, "occurred": frame["observed"] - i * DAY}))
    here = {"conversation_id": read.home}
    page = read(target=here, limit=2)
    o.ctx.equal("the newest page follows event IDs, not the platform's clock, and says where the next begins",
                (ids(page), page["has_more"], page["next_cursor"], all(r["observed_at"] for r in page["events"])),
                (rows[:2:-1], True, rows[3], True))
    o.erase(who, rows[3])
    following = read(target=here, limit=2, cursor=page["next_cursor"])
    last = read(target=here, limit=2, cursor=following["next_cursor"])
    o.ctx.equal("pages go on from a message erased since, to the end",
                [(ids(p), p["has_more"]) for p in (following, last)], [([rows[2], rows[1]], True), ([rows[0]], False)])
    up = read(target=here, order="oldest", limit=2, cursor=rows[1])
    o.ctx.equal("reading upwards from a message skips the erased one", (ids(up), up["has_more"]),
                ([rows[2], rows[4]], False))
    o.ctx.witness(REPOSITORY + "test_id_pages_continue_after_deleted_tail_and_native_time_is_not_order",
                  "the newest page follows event IDs, not the platform's clock, and says where the next begins",
                  "pages go on from a message erased since, to the end",
                  "reading upwards from a message skips the erased one")


def candidates(o, bot):
    who, first, read = opening(o, bot, 3002, "abcd 京 电动车")
    for _ in range(2):
        o.say(who, "abc ... bcd", bot, 3002)
    last = o.say(who, "abcd", bot, 3002)
    page = read(view="search", keyword="abcd", limit=1)
    after = read(view="search", keyword="abcd", limit=1, cursor=page["next_cursor"])
    o.ctx.equal("messages that only share a search word's pieces neither fill a page nor end the search",
                (ids(page), page["has_more"], page["matched_fields"], ids(after), after["has_more"]),
                ([last], True, {str(last): ["content"]}, [first], False))
    either = read(view="search", keyword="无匹配 京", match="any", limit=1)
    without = read(view="search", exclude=["abcd"], order="oldest")
    o.ctx.equal("any word is enough when asked so, and an excluded word drops only the messages that hold it",
                (ids(either), either["has_more"], [r["content"] for r in without["events"]]),
                ([first], False, ["abc ... bcd"] * 2))
    o.ctx.witness(REPOSITORY + "test_fts_false_positives_do_not_truncate_or_duplicate_matches",
                  "messages that only share a search word's pieces neither fill a page nor end the search",
                  "any word is enough when asked so, and an excluded word drops only the messages that hold it")


def several(o, bot):
    said = "電動車 archive"
    who, first, read = opening(o, bot, 3003, said)
    second = o.say(who, said, bot, 3004)
    outside = o.say(who, said, bot)
    other = o.say(o.person(), said, bot, 3004)
    third = o.say(who, said, bot, 3004)
    last = o.say(who, said, bot, 3003)
    asked = {"view": "search", "source": GROUPS, "keyword": "电动车", "person_id": who["person"], "limit": 2}
    page = read(**asked)
    after = read(**asked, cursor=page["next_cursor"])
    up = read(**asked, order="oldest", cursor=first)
    o.ctx.equal("one search pages through two groups in one order, and keeps to the author it names",
                [(ids(p), p["has_more"], p["next_cursor"]) for p in (page, after, up)],
                [([last, third], True, third), ([second, first], False, None), ([second, third], True, third)])
    o.ctx.check("neither the author's private message nor another person's is among them",
                not {outside, other} & set(ids(page) + ids(after) + ids(up))
                and {r["author_person_id"] for r in page["events"] + after["events"]} == {who["person"]})
    o.ctx.equal("a search with no conversation to read finds nothing",
                read(view="search", source={"platform": "telegram"}, keyword="电动车")["events"], [])
    o.ctx.witness(REPOSITORY + "test_multi_conversation_pages_merge_matches_and_keep_original_authors",
                  "one search pages through two groups in one order, and keeps to the author it names",
                  "neither the author's private message nor another person's is among them",
                  "a search with no conversation to read finds nothing")


def plain(o, bot):
    # Only this scene's messages are this late.
    since = datetime.datetime.fromtimestamp((o.at + 1) / 1000, datetime.timezone.utc).isoformat()
    who, first, read = opening(o, bot, 3006, "original 0")
    rows = [first] + [o.say(who, "original %d" % i, bot, 3005 if i % 2 else 3006) for i in range(1, 8)]
    for order, expected in (("recent", rows[::-1]), ("oldest", rows)):
        page = read(view="search", source=GROUPS, order=order, limit=2, start_at=since)
        name = "a dated listing of two groups starts with the %s messages" % ("newest" if order == "recent" else "oldest")
        o.ctx.equal(name, (ids(page), page["has_more"], page["next_cursor"]), (expected[:2], True, expected[1]))
        o.ctx.witness(REPOSITORY + "test_plain_multi_source_pages_keep_original_order_and_cursor[%s]" % order, name)


def sparse(o, bot):
    who, first, read = opening(o, bot, 3007, "message")
    rows = [first] + [o.say(who, [text("message"), *([media("image")] if i == 2 else [])], bot, 3007)
                      for i in range(1, 12)]
    page = read(view="search", has=["image"], limit=20)
    name = "one picture among twelve messages is found by its kind alone"
    o.ctx.equal(name, (ids(page), page["has_more"], page["next_cursor"]), ([rows[2]], False, None))
    o.ctx.witness(REPOSITORY + "test_sparse_media_without_text_keeps_media_ids_as_candidates", name)


def neighbours(o, bot):
    picture = [text("电动车"), media("image")]
    who, before_a, read = opening(o, bot, 3008, "first context")
    before_b = o.say(who, "second context", bot, 3009)
    first = o.say(who, picture, bot, 3008)
    outside = o.say(who, picture, bot)
    second = o.say(who, picture, bot, 3009)
    after_a = o.say(who, "first tail", bot, 3008)
    after_b = o.say(who, "second tail", bot, 3009)
    page = read(view="search", source=GROUPS, keyword="电动车", has=["image"], context_before=1, context_after=1)
    name = "each picture found in two groups brings the neighbours of its own group"
    o.ctx.equal(name, (ids(page), ids(page, "context"), outside in ids(page) + ids(page, "context")),
                ([second, first], [before_a, before_b, after_a, after_b], False))
    o.ctx.witness(REPOSITORY + "test_multi_conversation_media_hits_keep_each_neighbors_in_its_original_scene", name)


def speech(o, bot):
    who = o.person()
    before = o.say(who, "ordinary context", bot, 3010)
    center = o.say(who, [media("image")] * 3 + [media("record")], bot, 3010, accept=True)
    after = o.say(who, "other context", bot, 3010)
    read = o.reader(who, center)
    o.transcribe(read, who, ("current", 3, "電動車"), ("reply", 1, "引用独有"))
    page = read(view="search", keyword="电动车", context_before=1, context_after=1)
    o.ctx.equal("a word only spoken finds the message and names the spoken part, with unfiltered neighbours",
                (ids(page), page["matched_fields"], page["events"][0]["asr"], ids(page, "context")),
                ([center], {str(center): ["audio_transcript:3"]},
                 [{"segment_index": 3, "text": "電動車", "source": "current"}], [before, after]))
    o.ctx.equal("a word spoken only in the quoted message finds nothing",
                read(view="search", keyword="引用独有")["events"], [])

    # A linked voice is read from its own source, never from the caller's supplied reply text.
    speaker = o.person()
    original = o.say(speaker, [text("原文"), media("record")], bot, 3110, accept=True, native_id="voice-original")
    o.transcribe(o.reader(speaker, original), speaker, ("current", 1, "引用独有"))
    before = o.say(who, "ordinary context", bot, 3110)
    quote = {"type": "reply", "native_id": "voice-original"}
    center = o.say(who, [quote, media("image"), media("image"), media("record")], bot, 3110, accept=True)
    after = o.say(who, "other context", bot, 3110, accept=True)
    o.transcribe(o.reader(who, center), who, ("current", 3, "電動車"), ("reply", 1, "伪造的引用"))
    # Erasure may revoke the replying execution itself. Read from its independent neighbour.
    read = o.reader(who, after)
    query = dict(view="search", keyword="电动车", context_before=1, context_after=1)
    page = read(**query)
    current = {"segment_index": 3, "text": "電動車", "source": "current"}
    linked = {"segment_index": 1, "text": "引用独有", "source": "reply"}
    o.ctx.equal("a speech hit includes the visible original voice without changing hits or neighbours",
                (ids(page), page["matched_fields"], page["events"][0]["asr"], ids(page, "context")),
                ([center], {str(center): ["audio_transcript:3"]}, [current, linked], [before, after]))
    o.ctx.equal("quoted speech finds only its original author",
                ids(read(view="search", keyword="引用独有")), [original])
    o.erase(speaker, original)
    o.ctx.equal("erasing the original removes its speech from the reply",
                read(**query)["events"][0]["asr"], [current])


def metadata(o, bot):
    quoted = {"type": "reply", "native_id": "outside-image",
              "snapshot": {"text": "quoted", "segments": [], "attachments": ["image"]}}
    who, first, read = opening(o, bot, 3011, content=[quoted, text("a"), media("record")], occurred=EARLY)
    late = o.person()
    last = o.say(late, [text("b"), media("audio")], bot, 3011, occurred=EARLY + DAY // 24)
    o.op("person", "merge", late["person"], who["person"])
    page = read(view="search", person_id=who["person"], has=["audio"], keyword="a b", match="any")
    o.ctx.equal("a merged person's search finds both accounts' speech, each still under its first author",
                [(r["event_id"], r["author_person_id"]) for r in page["events"]],
                [(last, late["person"]), (first, who["person"])])
    o.ctx.equal("a picture in the quoted message is not the message's own",
                read(view="search", has=["image"])["events"], [])
    dated = read(view="search", start_at="2026-09-01T08:00:00", end_at="2026-09-01T09:00:00", keyword="a")
    o.ctx.equal("a date without an offset is read at UTC+8", ids(dated), [first])
    o.ctx.witness(REPOSITORY + "test_metadata_uses_original_author_current_family_and_own_media",
                  "a merged person's search finds both accounts' speech, each still under its first author",
                  "a picture in the quoted message is not the message's own",
                  "a date without an offset is read at UTC+8")


def edges(o, bot):
    who, _, read = opening(o, bot, 3012)
    rows = [o.say(who, "edge", bot, 3012, occurred=EARLY + ms) for ms in (123, 124, 125)]
    page = read(view="search", keyword="edge", start_at="2026-09-01T00:00:00.123500Z",
                end_at="2026-09-01T00:00:00.124500Z")
    o.ctx.equal("a bound between two milliseconds starts after the one and ends after the other", ids(page), [rows[1]])


def oldest(o, bot):
    who, _, read = opening(o, bot, 3013, "first")
    removed = o.say(who, "removed", bot, 3013)
    o.erase(who, removed)
    newest = o.say(who, "new", bot, 3013)
    page = read(cursor=removed, order="oldest")
    name = "reading on from an erased newest message still meets the one that came after it"
    o.ctx.equal(name, (newest > removed, ids(page)), (True, [newest]))
    o.ctx.witness(REPOSITORY + "test_oldest_cursor_never_misses_new_event_after_deleted_maximum", name)


def family(o, bot):
    said = "同族稀有证据"
    who, _, read = opening(o, bot, 3014)
    people = [o.person() for _ in range(3)]
    rows = [o.say(p, said, bot, 3014) for p in people]
    other = o.say(people[1], said, bot)
    names = [p["person"] for p in people]
    o.op("person", "merge", names[0], names[1])
    o.op("person", "merge", names[1], names[2])
    found = [read(view="search", target={"conversation_id": read.home}, keyword=said, person_id=p, order="oldest")
             for p in names]
    name = "any member of a twice merged person finds all their messages here, each under its first author"
    o.ctx.equal(name, [[(r["event_id"], r["author_person_id"]) for r in page["events"]] for page in found],
                [list(zip(rows, names))] * 3)
    o.ctx.check("the merged person's message in another conversation stays there",
                all(other not in ids(page) for page in found))
    o.ctx.witness(REPOSITORY + "test_merged_family_text_query_keeps_original_authors_and_separate_conversations",
                  name, "the merged person's message in another conversation stays there")


def continuation(o, bot):
    # Upstream drops the middle message as a duplicate utterance, which Core has no such state for: it is erased.
    who = o.person()
    waiting = o.say(who, [media("audio")], bot, 3015, accept=True)
    read = o.reader(who, waiting)
    middle = o.say(who, "电动车", bot, 3015)
    newest = o.say(who, "电动车", bot, 3015)
    first = read(view="search", keyword="电动车", limit=1)
    o.transcribe(read, who, ("current", 0, "電動車"))
    o.say(who, "电动车", bot, 3015)
    o.erase(who, middle)
    after = read(view="search", keyword="电动车", limit=1, cursor=first["next_cursor"])
    o.ctx.equal("the next page takes in speech written down since, and repeats nothing newer",
                (ids(first), first["has_more"], ids(after), after["matched_fields"], after["has_more"]),
                ([newest], True, [waiting], {str(waiting): ["audio_transcript:0"]}, False))


WORDS = (("三", "三千", "all", True), ("三千", "三千", "all", True), ("電動車", "电动车", "phrase", True),
         ("乾", "乾坤", "all", True), ("於", "於世成", "all", True), ("ＡＢＣ", "abc", "all", True),
         ("café", "cafe\u0301", "all", True), ("a b", "ab", "phrase", False), ("a\n b", "a\t b", "phrase", True),
         ("京 电动车", "京", "any", True), ("京 电动车", "京", "all", False),
         ('NOT OR " * % _ -', 'NOT OR " * % _ -', "phrase", True), ("🙂", "你好🙂", "all", True))


def literal(o, bot):
    who, _, read = opening(o, bot, 3016)
    said = {content: o.say(who, content, bot, 3016) for content in dict.fromkeys(row[1] for row in WORDS)}
    for keyword, content, mode, expected in WORDS:
        found = ids(read(view="search", keyword=keyword, match=mode, limit=50))
        name = "searching %s for %r %s %r" % (mode, keyword, "finds" if expected else "does not find", content)
        o.ctx.equal(name, said[content] in found, expected)
        # pytest writes a parameter outside ASCII, and a control character, as its escape.
        node = "-".join((keyword, content, mode, str(expected))).encode("unicode_escape").decode("ascii")
        o.ctx.witness(LITERAL + "test_literal_semantics_and_fts_cover_true_matches[%s]" % node, name)


def fields(o, bot):
    parts = [text("甲"), media("image"), media("record"), media("image"), media("image"), media("record")]
    who, event, read = opening(o, bot, 3017, content=parts)
    o.transcribe(read, who, ("current", 2, "乙丙"), ("current", 5, "丁戊"), ("reply", 1, "只在回复中的原话"))

    def matched(keyword, match="all"):
        return read(view="search", keyword=keyword, match=match)["matched_fields"].get(str(event))

    o.ctx.equal("words are matched in the text and in each spoken part, and all of them may be met apart",
                [matched("乙丙"), matched("甲 丁")], [["audio_transcript:2"], ["content", "audio_transcript:5"]])
    o.ctx.equal("a phrase never runs from one part into the next",
                [matched("丙丁", "phrase"), matched("甲乙", "phrase")], [None, None])
    o.ctx.equal("neither quoted speech nor the names of the transcript's fields are searched",
                [matched("回复"), matched("segment_index source current")], [None, None])
    o.ctx.witness(LITERAL + "test_fields_are_independent_and_reply_speech_is_not_evidence",
                  "words are matched in the text and in each spoken part, and all of them may be met apart",
                  "a phrase never runs from one part into the next",
                  "neither quoted speech nor the names of the transcript's fields are searched")


def excluded(o, bot):
    who, apart, read = opening(o, bot, 3018, content=[text("abc"), media("record")])
    o.transcribe(read, who, ("current", 1, "bcd"))
    whole = o.say(who, [text("abcd"), media("record")], bot, 3018, accept=True)
    o.transcribe(o.reader(who, whole), who, ("current", 1, "bcd"))
    folded = o.say(who, "Ａ\u030a\t B", bot, 3018)
    page = read(view="search", exclude=["abcd", "  "], order="oldest")
    o.ctx.equal("an excluded word drops the message that holds it, not one whose parts hold its pieces",
                (ids(page), page["matched_fields"]), ([apart, folded], {str(apart): [], str(folded): []}))
    o.ctx.equal("width, case, combining marks and spaces are folded alike on both sides",
                ids(read(view="search", keyword="å b", match="phrase")), [folded])
    o.ctx.witness(LITERAL + "test_exclude_is_exact_even_when_grams_appear_in_different_fields",
                  "an excluded word drops the message that holds it, not one whose parts hold its pieces",
                  "width, case, combining marks and spaces are folded alike on both sides")


def conversations(o, bot):
    who, _, read = opening(o, bot, 3019, "上海")
    other = o.say(who, "京", bot, 3020)
    name = "a one letter word is found in the conversation that has it and not in the one asked instead"
    o.ctx.equal(name, [ids(read(view="search", keyword="京", target={"conversation_id": entry}))
                       for entry in (read.home, o.entry(other))], [[], [other]])
    o.ctx.witness(LITERAL + "test_scope_prefix_and_short_terms_do_not_match_other_conversations", name)


def transcripts(o, bot):
    who, _, read = opening(o, bot, 3021)
    voice = o.say(who, [media("record")], bot, 3021, accept=True)
    o.transcribe(o.reader(who, voice), who, ("current", 0, "自己的語音"), ("reply", 1, "引用別人的話"))
    found = [ids(read(view="search", keyword=word)) for word in ("自己的语音", "引用", "segment_index")]
    o.ctx.equal("only what the message itself says is searchable in its transcript", found, [[voice], [], []])
    o.erase(who, voice)
    o.ctx.equal("an erased voice message leaves the search", ids(read(view="search", keyword="自己的语音")), [])
    o.ctx.witness(INDEX + "test_asr_indexes_only_current_speech_and_delete_removes_it",
                  "only what the message itself says is searchable in its transcript",
                  "an erased voice message leaves the search")


def forgotten(o, bot):
    gone = o.person()
    first = o.say(gone, "秘密記錄", bot, 3022)
    who, event, read = opening(o, bot, 3022, content=[
        text("引用 %s 的记录" % gone["person"]),
        {"type": "mention", "account": gone["account"], "native": gone["native"], "label": "已离开的人"}])
    o.ctx.equal("before the forget the words are found", ids(read(view="search", keyword="秘密")), [first])
    o.op("privacy", "forget", "ledger-forget", gone["person"], why="forgetting a person")
    o.ctx.equal("a forgotten person's words leave the search, and a message naming them says a forgotten user",
                [ids(read(view="search", keyword=word)) for word in ("秘密", "已删除用户")], [[], [event]])
    o.ctx.witness(INDEX + "test_person_forget_removes_owned_index_and_redacts_mentions",
                  "before the forget the words are found",
                  "a forgotten person's words leave the search, and a message naming them says a forgotten user")


def merged(o, bot):
    who, _, read = opening(o, bot, 3023)
    original = o.say(who, "original entry history", bot)
    target = o.person()
    other = o.say(target, "target entry history", bot)
    o.op("person", "merge", who["person"], target["person"])
    page = read(target={"person_id": target["person"]})
    alone = read(target={"conversation_id": o.entry(original)})
    o.ctx.equal("after a merge the person's two private chats are read together, each its own source",
                (ids(page), {s["conversation_id"] for s in page["sources"]}),
                ([other, original], {o.entry(original), o.entry(other)}))
    o.ctx.equal("one of them is read alone, and its message keeps its first author",
                ([s["conversation_id"] for s in alone["sources"]], alone["events"][0]["person_id"]),
                ([o.entry(original)], who["person"]))
    o.ctx.witness(SOCIAL + "test_history_discovers_original_entries_after_person_merge[False]",
                  "after a merge the person's two private chats are read together, each its own source",
                  "one of them is read alone, and its message keeps its first author")


def disabled(o, bot):
    who, target = o.person(), o.person()
    original, other = o.say(who, "original entry history", bot), o.say(target, "target entry history", bot)
    o.op("person", "set-enabled", who["person"], "false", why="disabling a person")
    o.op("person", "merge", who["person"], target["person"], why="merging a disabled person")
    _, _, read = opening(o, bot, 3034)
    page = read(target={"person_id": target["person"]})
    alone = read(target={"conversation_id": o.entry(original)})
    o.ctx.equal("a disabled person's chat is read with the person they became, each its own source",
                (ids(page), {s["conversation_id"] for s in page["sources"]}),
                ([other, original], {o.entry(original), o.entry(other)}))
    o.ctx.equal("a disabled person's chat is read alone, and its message keeps its first author",
                ([s["conversation_id"] for s in alone["sources"]], alone["events"][0]["person_id"]),
                ([o.entry(original)], who["person"]))
    o.ctx.equal("reading them sends nothing", o.rows("SELECT count(*) FROM social_outbound"), [(0,)])
    o.ctx.witness(SOCIAL + "test_history_discovers_original_entries_after_person_merge[True]",
                  "a disabled person's chat is read with the person they became, each its own source",
                  "a disabled person's chat is read alone, and its message keeps its first author",
                  "reading them sends nothing")


def transferred(o, bot):
    who, target = o.person(), o.person()
    original = o.say(who, "before transfer", bot)
    o.at += 1000
    moved = o.op("account", "transfer", who["assignment"], o.at, o.at, "--person", target["person"],
                 why="an account changing hands")
    current = o.say(who, "after transfer", bot)
    _, _, read = opening(o, bot, 3035)
    pages = [read(target={"binding_id": binding}) for binding in (who["assignment"], moved["assignment"])]
    o.ctx.equal("an account that changed hands has a conversation for each owner, with that owner's messages",
                (o.entry(original) != o.entry(current),
                 [([s["conversation_id"] for s in page["sources"]],
                   [(row["event_id"], row["person_id"]) for row in page["events"]]) for page in pages]),
                (True, [([o.entry(original)], [(original, who["person"])]),
                        ([o.entry(current)], [(current, target["person"])])]))
    o.ctx.witness(SOCIAL + "test_account_transfer_keeps_original_binding_conversation_and_author",
                  "an account that changed hands has a conversation for each owner, with that owner's messages")


def entries(o, bots):
    who, _, read = opening(o, bots["qq"], 3024)
    first = o.say(who, "entry-a", bots["qq"])
    second = o.say(who, "entry-b", bots["second"])
    page = read(target={"person_id": who["person"]})
    alone = read(target={"conversation_id": o.entry(second)})
    o.ctx.equal("one person's private chats with two of Yuki's accounts are read together and stay two sources",
                (ids(page), {s["conversation_id"] for s in page["sources"]}, len(page["sources"])),
                ([second, first], {o.entry(first), o.entry(second)}, 2))
    o.ctx.equal("one of the two chats is read alone under the same person",
                [(r["event_id"], r["person_id"]) for r in alone["events"]], [(second, who["person"])])
    o.ctx.witness(SOCIAL + "test_same_person_multiple_entries_query_together_without_merging_sources",
                  "one person's private chats with two of Yuki's accounts are read together and stay two sources",
                  "one of the two chats is read alone under the same person")


def switched(o, bots):
    who = o.person()
    old = o.say(who, "old Presence", bots["qq"], accept=True, native_id="same-platform-id")
    read = o.reader(who, old)
    new = o.say(who, "new Presence", bots["second"])
    collision = o.say(o.person(), "other conversation", bots["second"], native_id="same-platform-id")

    def near(entry, event, after=2):
        page = read(view="around", target={"conversation_id": entry}, event_id=event, before=0, after=after)
        return page["center_status"], ids(page)

    here, there, lost = o.entry(old), o.entry(new), ("unavailable", [])
    o.ctx.equal("a message is found around only in its own chat, not in the same person's chat with another account",
                [near(there, old), near(here, old), near(there, collision, 0)], [lost, ("available", [old]), lost])
    o.write(lambda db: o.window(db, here))
    answer = o.say(who, [{"type": "reply", "native_id": "same-platform-id"}, text("reply")], bots["qq"])
    o.ctx.equal("a new window moves the message nowhere, and a reply still names it",
                [near(there, old, 0), near(here, answer, 0), read(limit=1)["events"][0]["reply_to_event_id"]],
                [lost, ("available", [answer]), old])
    o.ctx.witness(AROUND + "test_history_around_keeps_original_event_across_presence_switch",
                  "a message is found around only in its own chat, not in the same person's chat with another account",
                  "a new window moves the message nowhere, and a reply still names it")


def streamed(o, bots):
    who, _, read = opening(o, bots["qq"], 3025, "abc")
    rows = []

    def prepare(db):
        rows.extend(o.bulk(db, who, bots["qq"], read.home, ["abcd", *["abc ... bcd"] * 150, "abcd"],
                           [media("image", "unrelated" * 1024)]))

    def ask():
        first, last = rows[0], rows[-1]
        for label, extra in (("no filter", {}), ("a date", {"start_at": "2020-01-01T00:00:00Z"}),
                             ("a kind of attachment", {"has": ["image"]})):
            found = [read(view="search", keyword="abcd", limit=1, cursor=cursor, **extra) for cursor in (None, last)]
            empty = read(view="search", keyword="abcd", exclude=["abcd"], **extra)
            o.ctx.equal("150 near misses between two hits change no page with " + label,
                        [(ids(p), p["has_more"], p["next_cursor"]) for p in (*found, empty)],
                        [([last], True, last), ([first], False, None), ([], False, None)])
        without = read(view="search", exclude=["abc"])
        o.ctx.equal("excluding a piece they all share leaves nothing", (ids(without), without["has_more"]), ([], False))
        o.ctx.witness(REPOSITORY + "test_streamed_candidates_keep_exact_pages_with_dates_media_and_large_false_rows",
                      "150 near misses between two hits change no page with no filter",
                      "150 near misses between two hits change no page with a date",
                      "150 near misses between two hits change no page with a kind of attachment",
                      "excluding a piece they all share leaves nothing")
    return prepare, ask


def distant(o, bots):
    who, _, read = opening(o, bots["qq"], 3026)
    rows = []

    def prepare(db):
        rows.extend(o.bulk(db, who, bots["qq"], read.home,
                           ["命中" if i in (2, 3, 46) else "context %d" % i for i in range(50)]))

    def ask():
        page = read(view="search", keyword="命中", context_before=2, context_after=2)
        name = "hits far apart share their overlapping neighbours and leave out what lies between"
        o.ctx.equal(name, (ids(page), ids(page, "context"), set(page["matched_fields"])),
                    ([rows[i] for i in (46, 3, 2)], [rows[i] for i in (0, 1, 4, 5, 44, 45, 47, 48)],
                     {str(rows[i]) for i in (2, 3, 46)}))
        o.ctx.witness(REPOSITORY + "test_distant_hits_merge_overlapping_context_without_returning_the_middle", name)
    return prepare, ask


def around(o, bots):
    who, first, read = opening(o, bots["qq"], 3027, "0")
    rows = [first] + [o.say(who, str(i), bots["qq"], 3027) for i in range(1, 4)]

    def ask():
        wide = read(view="around", event_id=rows[0], before=8, after=8)
        narrow = read(view="around", event_id=rows[1], before=0, after=0)
        o.ctx.equal("a new window hides neither an old message nor its neighbours",
                    [(p["center_status"], p["center_event_id"], ids(p)) for p in (wide, narrow)],
                    [("available", rows[0], rows), ("available", rows[1], [rows[1]])])
        # Reading waits for nothing else to be indexed, so another writer can keep the store meanwhile.
        with closing(sqlite3.connect(o.svc.data / "core.sqlite", timeout=10, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            held = read(limit=1)
            db.execute("ROLLBACK")
        o.ctx.equal("history is read while another writer holds the store", ids(held), [rows[3]])
        o.ctx.witness(REPOSITORY + "test_around_reads_permanent_neighbors_and_queries_remain_readonly",
                      "a new window hides neither an old message nor its neighbours",
                      "history is read while another writer holds the store")
    return (lambda db: o.window(db, read.home)), ask


def tags(o, bots):
    bot = bots["qq"]
    who, _, read = opening(o, bot, 3028)
    first, second, other = o.person(), o.person(), o.person()
    rows = [o.say(p, "稀有词", bot, 3028) for p in (first, second, other)]
    o.op("person", "merge", second["person"], first["person"])
    sends = []

    def ask():
        found = read(view="search", keyword="不存在 稀有词", match="any", person_id=first["person"],
                     author_kind="person", order="oldest")
        name = "one word finds a merged person's messages by author, and Yuki's own by hers"
        o.ctx.equal(name, (ids(found), ids(read(view="search", keyword="稀有词", author_kind="yuki"))),
                    (rows[:2], [sends[0][1]]))
        o.ctx.witness(LITERAL + "test_original_author_tags_share_one_text_match_and_family_union", name)
    return (lambda db: sends.append(o.sent(db, read, who, bot, "稀有词", 1))), ask


def resets(o, bots):
    who, source, read = opening(o, bots["qq"], 3029)
    sends = []

    def prepare(db):
        sends.append(o.sent(db, read, who, bots["qq"], "after reset", 2))
        o.window(db, read.home)

    def ask():
        page = read()
        name = "a plain reading after a new window still has the messages from before it"
        o.ctx.equal(name, (ids(page), page["events"][0]["content"]), ([sends[0][1], source], "after reset"))
        o.ctx.witness(SOCIAL + "test_permanent_group_history_survives_new_context_window", name)
    return prepare, ask


def pair(o, bots, group, numbers, window=False):
    """Two sends of one turn, and the reader whose turn it is."""
    who, _, read = opening(o, bots["qq"], group)
    sends = []

    def prepare(db):
        for number, said in zip(numbers, ("original anchor", "new current")):
            sends.append(o.sent(db, read, who, bots["qq"], said, number))
        if window:
            o.window(db, read.home)
    return who, read, sends, prepare


def anchors(o, bots):
    _, read, sends, prepare = pair(o, bots, 3030, (3, 4), window=True)

    def ask():
        (operation, first), (_, second) = sends
        page = read(target={"operation_id": operation})
        near = read(view="around", target={"operation_id": operation}, event_id=second)
        o.ctx.equal("a send's receipt opens the conversation it went to and names its message, after a new window too",
                    (ids(page)[:2], page["receipt_anchor"]["event_id"], page["anchor_status"]),
                    ([second, first], first, "available"))
        o.ctx.equal("another message of that conversation can be the centre, with the receipt kept",
                    (ids(near), near["center_status"], near["receipt_anchor"]["event_id"],
                     near["receipt_anchor"]["event"]["event_id"]), ([second], "available", first, first))
        o.ctx.witness(INTERFACES + "test_operation_anchor_and_permanent_history_survive_new_context_window",
                      "a send's receipt opens the conversation it went to and names its message, after a new window too",
                      "another message of that conversation can be the centre, with the receipt kept")
    return prepare, ask


def deleted(o, bots):
    who, _, read = opening(o, bots["qq"], 3031)
    sends = []

    def prepare(db):
        sends.append(o.sent(db, read, who, bots["qq"], "old confirmed body", 5))
        db.execute("UPDATE social_outbound SET body='{}' WHERE child=?", (sends[0][0],))

    def ask():
        operation, event = sends[0]
        target = {"operation_id": operation}
        page = read(target=target)
        o.ctx.equal("a deleted send's receipt keeps its message's ID and its success, and says the message is missing",
                    (page["receipt_anchor"]["event_id"], page["anchor_status"], page["receipt_status"], event in ids(page)),
                    (event, "missing", "succeeded", False))
        newer = o.say(who, "current approved fact", bots["qq"], 3031)
        near = read(view="around", target=target, event_id=newer)
        o.ctx.equal("a later message can be read around in its place, and the receipt still names the first",
                    ([r["content"] for r in near["events"]], near["center_status"], near["receipt_anchor"]["event_id"],
                     near["anchor_status"]), (["current approved fact"], "available", event, "missing"))
        o.ctx.witness(INTERFACES + "test_deleted_receipt_anchor_returns_original_identity_and_allows_only_normal_new_anchor",
                      "a deleted send's receipt keeps its message's ID and its success, and says the message is missing",
                      "a later message can be read around in its place, and the receipt still names the first")
    return prepare, ask


def paging(o, bots):
    _, read, sends, prepare = pair(o, bots, 3032, (6, 7))

    def ask():
        (operation, first), (_, second) = sends
        target = {"operation_id": operation}
        empty = read(view="search", target=target, keyword="not-present")
        o.ctx.equal("a search that finds nothing still shows the receipt's own message",
                    (ids(empty), empty["receipt_anchor"]["event"]["content"]), ([], "original anchor"))
        newest = read(target=target, limit=1)
        after = read(target=target, limit=1, cursor=newest["next_cursor"])
        o.ctx.equal("the receipt's message comes beside a page without it, and not twice on the page that has it",
                    (ids(newest), newest["receipt_anchor"]["event"]["event_id"], ids(after),
                     "event" in after["receipt_anchor"]), ([second], first, [first], False))
        o.ctx.witness(INTERFACES + "test_operation_search_and_paging_keep_query_semantics_separate_from_receipt_anchor",
                      "a search that finds nothing still shows the receipt's own message",
                      "the receipt's message comes beside a page without it, and not twice on the page that has it")
    return prepare, ask


def filtered(o, bots):
    who, _, read = opening(o, bots["qq"], 3033)
    sends = []

    def ask():
        page = read(target={"operation_id": sends[0][0]}, source={"platform": "telegram"})
        name = "a platform the send did not go to keeps its success and shows no message"
        o.ctx.equal(name, (page["receipt_status"], page["anchor_status"], page["events"], page["sources"]),
                    ("succeeded", "unavailable", [], []))
        o.ctx.witness(SCOPE + "test_filtered_receipt_keeps_effect_and_actual_evidence", name)
    return (lambda db: sends.append(o.sent(db, read, who, bots["qq"], "receipt proof", 8))), ask
