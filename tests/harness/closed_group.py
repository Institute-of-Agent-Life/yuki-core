"""A group that a superuser closed (upstream test_group_off_plugins_e2e.py): nothing said there reaches a plugin or the
ledger, other conversations go on, and a plugin publishes nothing there."""
from contextlib import ExitStack

NODES = "tests/integration/test_group_off_plugins_e2e.py::"
HERE, THERE = "713", "714"


def scenes(s, space, namespace, expect, ack, quiet):
    """After the section that leaves group 705 closed, which is where the notifications go."""
    ctx = s.ctx
    s.configure("env")
    with s.o.svc.running(environment={**s.env, "AI_PREFIX": "!ai"}), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))
        before = len(s.invoked())
        peer.send(s.packet("/ai off", group=HERE, user="200"))
        ctx.check("the superuser closes the group", s.replied(peer).startswith("已停用群"))
        unheard = [s.packet(text, group=HERE, user=user) for text, user in (
            ("/game 养成", "200"), ("/ai plugin list", "200"), ("!ai 在吗", "200"), ("普通消息", "201"),
            ("!ai 在吗", "201"), ("/ai on", "201"))]
        for packet in unheard:
            peer.send(packet)
        peer.send(s.packet("/game elsewhere", group=THERE, user="200"))
        peer.send(s.packet("/game private", private=True))
        s.until(lambda: s.invoked()[before:] == ["/game elsewhere", "/game private"])
        ctx.equal("a closed group's commands, calls and words are not stored, and a member cannot open it",
                  ([s.event(packet["message_id"]) for packet in unheard], s.route(HERE)), ([[]] * 6, [(None, 0)]))
        ctx.check("the closed group is sent nothing", quiet(peer))
        peer.send(s.packet("/ai on", group=HERE, user="200"))
        ack(peer, expect(peer, "get_group_member_info"), {"user_id": 100, "group_id": int(HERE)})
        ctx.check("the superuser opens it again", s.replied(peer).startswith("已启用当前群"))
        peer.send(s.packet("/game again", group=HERE, user="200"))
        s.until(lambda: s.invoked()[before + 2:] == ["/game again"])

        def published(key, group, entry):
            rpc = s.publish(key, {"target_type": "group", "target_id": space("qq", namespace, group),
                                  "conversation_id": entry}, "定时通知")
            return "result" in s.until(lambda: s.replies([rpc]))[rpc]

        refused = "a notification to a closed group is not accepted"
        ctx.equal(refused, (s.route("705"), published("tick-closed", "705", s.notice_entry), s.rows(
            "SELECT count(*) FROM notification_publications WHERE plugin='game' AND event_key LIKE '%tick-closed%'")),
                  ([(None, 0)], False, [(0,)]))
        accepted = "a notification to an open group is accepted"
        ctx.check(accepted, published("tick-open", "710", s.bare_entry))
        ack(peer, expect(peer, "send_group_msg"), {"message_id": 9560})
        ctx.witness(NODES + "test_plugin_notification_to_closed_group_is_refused", refused, accepted)
    return {"invoked": s.invoked()[before:]}
