"""Files people send on QQ, read from the platform: by the ID and the conversation of the message that brought them, and
never by a name or a path of the gateway's machine."""
import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor

from tests.harness.message_views import asked_for
from tests.harness.skills import Site
from tests.harness.social_delivery import GROUPS, at, text

FILES = "tests/unit/test_onebot_file_download.py::"
QUOTED_FILE = "tests/integration/test_event_render_purity_e2e.py::test_quoted_file_links_to_yukis_outbound_event"
GATEWAY = "tests/unit/test_platform_media_gateway.py::"
PDF = "%PDF-1.7\nfixture"
FILE = {"name": "example.pdf", "file": "example.pdf", "file_id": "native-file-id", "url": ""}
HASHED = {**FILE, "file_hash": "native-file-hash"}


class Shelf:
    def __init__(self, talk, site):
        self.talk, self.site, self.count = talk, site, 0
        site.document = PDF

    def message(self, *parts, group=None):
        """A message of the person called 200, in private or in a group, and its event."""
        talk = self.talk
        if group is not None:
            return talk.say(group, "200", "Owner", *parts)
        talk.mid += 1
        native = talk.mid
        talk.peers["100"].send({
            "post_type": "message", "message_type": "private", "sub_type": "friend", "self_id": 100, "user_id": 200,
            "message_id": native, "time": talk.epoch, "sender": {"nickname": "Owner"}, "message": list(parts)})
        return talk.o.until(lambda: talk.event(native))[0][0]

    def read(self, kind, data, answer=None, *, group=None, later=False, accepted=True):
        """The attachment of a message, read in its own turn or in a later one: what the platform was asked, the paths
        that were downloaded, and the digest of what was read, or why it was not."""
        talk, self.count = self.talk, self.count + 1
        event = self.message({"type": kind, "data": data}, group=group)
        turn = self.message(text("之前的附件"), group=group) if later else event
        execution = talk.o.op("ingress", "claim", turn, name="claim the message")["execution"]
        item, = talk.o.op("media", "metadata", execution, talk.o.actor, event,
                          name="the message has one attachment")["attachments"]
        return self.fetch(execution, event, item["attachment_index"], answer, accepted=accepted)

    def fetch(self, execution, event, index, answer=None, *, accepted=True):
        """One attachment of a message, read through the Bot called 100."""
        talk = self.talk
        del self.site.asked[:]
        peer, asked = talk.peers["100"], []
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(talk.o.svc.command, "operator", "media", "pin", execution, talk.o.actor, str(event),
                                  str(index), "read-%d" % self.count, "read.bin", "file",
                                  accepted=accepted,
                                  name="attachment %d is %s" % (self.count, "read" if accepted else "refused"))
            while not pending.done():
                if peer.idle(0.05):
                    continue
                frame = peer.receive()
                asked.append((frame["action"], frame["params"]))
                peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {}, **(answer or {})})
            found = pending.result(timeout=15)
        return asked, list(self.site.asked), found["sha256"] if accepted else found


def digest(content):
    return hashlib.sha256(content.encode()).hexdigest()


def scenes(ctx, talk, site):
    shelf, url = Shelf(talk, site), site.origin + "/native/fixture"
    given = {"data": {"url": url}}
    for later, when in ((False, "current"), (True, "stored")):
        for bare, shape in ((False, "filename-present"), (True, "id-only")):
            data = {"file_id": FILE["file_id"], "file_hash": "native-file-hash"} if bare else HASHED
            answer = {"data": {"status": "ok", "retcode": 0, "data": {"url": url}}} if bare else given
            name = "a private file is asked for by its ID, hash and person: %s, %s" % (shape, when)
            ctx.equal(name, shelf.read("file", data, answer, later=later), (
                [("get_private_file_url", {"file_id": "native-file-id", "user_id": 200, "file_hash": "native-file-hash"})],
                ["/native/fixture"], digest(PDF)))
            ctx.witness(FILES + "test_private_file_looks_up_its_original_id_and_hash[%s-%s]" % (shape, when), name)
        for busid, bus in ((None, "default-bus"), (73, "explicit-bus")):
            extra = {} if busid is None else {"busid": busid}
            name = "a group's file is asked for by its ID, group and bus: %s, %s" % (bus, when)
            ctx.equal(name, shelf.read("file", {**FILE, **extra}, given, group="time", later=later), (
                [("get_group_file_url", {"file_id": "native-file-id", "group_id": int(GROUPS["time"]), **extra})],
                ["/native/fixture"], digest(PDF)))
            ctx.witness(FILES + "test_group_file_uses_original_group_and_bus[%s-%s]" % (bus, when), name)

    for number, (direct, paths) in enumerate((
            ({"url": url}, ["/native/fixture"]), ({"file": site.origin + "/direct"}, ["/direct"]),
            ({"file": "base64://" + base64.b64encode(PDF.encode()).decode()}, []))):
        name = "a file that can be read as it came is not asked for: " + ("its URL", "its file", "its bytes")[number]
        ctx.equal(name, shelf.read("file", {**HASHED, **direct}), ([], paths, digest(PDF)))
        ctx.witness(FILES + "test_readable_original_skips_file_lookup[direct%d-paths%d]" % (number, number), name)

    said = b"RIFF admitted inline audio original"
    for locator in ("file", "url"):
        event = shelf.message({"type": "record", "data": {
            locator: "data:audio/wav;base64," + base64.b64encode(said).decode()}})
        execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
        reads = []
        for _ in range(2):
            shelf.count += 1
            reads.append(shelf.fetch(execution, event, 0))
        name = "a recording that came in its message is read from there, whole and as often as it is wanted: its " + locator
        ctx.equal(name, (reads, talk.o.rows("SELECT s.state,b.bytes FROM media_sources s JOIN media_objects b ON b.digest=s.digest "
                                            "WHERE s.event=?", event)),
                  ([([], [], hashlib.sha256(said).hexdigest())] * 2, [("cached", said)]))
        ctx.witness("tests/integration/test_media_cache_owner_regressions.py::"
                    "test_onebot_inline_audio_remains_shared_original_media[%s]" % locator, name)

    name = "the name of a file is never taken for its ID"
    asked, paths, why = shelf.read("file", {"file": "example.pdf", "name": "example.pdf", "url": ""}, later=True, accepted=False)
    ctx.equal(name, (asked, paths, "resource_unavailable" in why), ([], [], True))
    ctx.witness(FILES + "test_filename_alone_is_never_a_platform_file_id", name)
    for failure, answer, code in (
            ("action", {"status": "failed", "retcode": 100, "data": None}, "get_private_file_url_failed"),
            ("missing-url", {}, "get_private_file_url_invalid_response"),
            ("local-path", {"data": {"url": "/gateway/file.pdf"}}, "get_private_file_url_invalid_response")):
        asked, paths, why = shelf.read("file", HASHED, answer, later=True, accepted=False)
        name = "a file the platform gives no address for is refused with the reason, asked for once: " + failure
        ctx.equal(name, ([action for action, _ in asked], paths, code in why), (["get_private_file_url"], [], True))
        ctx.witness(FILES + "test_onebot_file_lookup_reports_failure_before_downloading[%s]" % failure, name)

    name = "a picture that came with its address is downloaded from it, and its file is not asked for"
    ctx.equal(name, shelf.read("image", {"file": "original-file", "url": url}), ([], ["/native/fixture"], digest(PDF)))
    name = "a picture whose address is none is asked for by its file"
    ctx.equal(name, shelf.read("image", {"file": "original-file", "url": "original-url"},
                               {"data": {"base64": base64.b64encode(PDF.encode()).decode()}}),
              ([("get_image", {"file": "original-file"})], [], digest(PDF)))
    encoded = {"data": {"base64": base64.b64encode(b"original bytes").decode()}}
    for kind, segment, action, params in (("image", "image", "get_image", {}),
                                          ("audio", "record", "get_record", {"out_format": "mp3"})):
        name = "the platform is asked for the bytes of its own file: " + kind
        ctx.equal(name, shelf.read(segment, {"file": "original-file"}, encoded),
                  ([(action, {"file": "original-file", **params})], [], digest("original bytes")))
        ctx.witness(GATEWAY + "test_qq_file_lookup_and_audio_conversion_are_adapter_owned[%s]" % kind, name)
    asked, paths, why = shelf.read("record", {"file": "original-file"}, {"data": {"file": "/private/gateway/original.mp3"}},
                                   accepted=False)
    name = "a path on the gateway's machine is not a file here"
    ctx.equal(name, ([action for action, _ in asked], paths, "resource_unavailable" in why), (["get_record"], [], True))
    ctx.witness(GATEWAY + "test_gateway_local_path_never_becomes_a_bot_filesystem_source", name)

    # An address is read wherever it is public, and nowhere else; what this deployment lists is the one exception.
    with Site() as inside:
        port = inside.origin.rpartition(":")[2]
        for address, code in (
                (inside.origin + "/a", "private_url"), ("http://localhost:%s/a" % port, "private_url"),
                ("http://2130706433:%s/a" % port, "private_url"), ("http://[::ffff:127.0.0.1]:%s/a" % port, "private_url"),
                ("http://169.254.169.254/latest/meta-data/", "private_url"), ("http://100.64.0.1/a", "private_url"),
                ("http://[64:ff9b::7f00:1]/a", "private_url"), ("http://metadata.internal/a", "private_url"),
                ("http://yuki.docker/a", "private_url"), ("http://owner:word@8.8.8.8/a", "invalid_url")):
            name = "a file is not read from an address that is not public: " + address.replace(port, "PORT")
            asked, _, why = shelf.read("file", {**HASHED, "url": address}, accepted=False)
            ctx.equal(name, (asked, inside.asked, code in why), ([], [], True))
        name = "nor when it is the platform that answers with it"
        asked, _, why = shelf.read("file", HASHED, {"data": {"url": inside.origin + "/a"}}, accepted=False)
        ctx.equal(name, ([action for action, _ in asked], inside.asked, "private_url" in why),
                  (["get_private_file_url"], [], True))
    quoted(ctx, shelf, given)
    uploads(ctx, shelf)


def quoted(ctx, shelf, given):
    """The file of a message that another one quotes, whether this service has that message or not."""
    talk, group = shelf.talk, GROUPS["time"]
    own = {"type": "file", "data": {**FILE, "file_id": "current-file-id"}}
    file = {"type": "file", "data": {**FILE, "file_id": "quoted-file-id"}}
    asks = [("get_group_file_url", {"file_id": "quoted-file-id", "group_id": int(group)})]

    def read(event, at=1):
        execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
        items = talk.o.op("media", "metadata", execution, talk.o.actor, event,
                          name="the message has its own file and the quoted one")["attachments"]
        shelf.count += 1
        return [(item["attachment_index"], item["type"]) for item in items], shelf.fetch(
            execution, event, items[at]["attachment_index"], given)

    peer = talk.peers["100"]
    peer.quotes = True

    def quote(*parts):
        """A message with these that quotes one the service never had: what was asked for it, and its event."""
        talk.mid += 1
        native = talk.mid
        peer.send({"post_type": "message", "message_type": "group", "sub_type": "normal", "group_id": int(group),
                   "self_id": 100, "user_id": 200, "message_id": native, "time": talk.epoch,
                   "sender": {"nickname": "Owner"}, "message": [{"type": "reply", "data": {"id": "999999904"}}, *parts]})
        frame = asked_for(peer)
        peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {
            "message_id": 999999904, "sender": {"user_id": 202, "nickname": "somebody"}, "message": [file]}})
        return frame, talk.o.until(lambda: talk.event(native))[0][0]

    frame, event = quote(own)
    _, mixed = quote({"type": "face", "data": {"id": "1"}}, {"type": "record", "data": {"file": "voice"}},
                     {"type": "card", "data": {"id": "card"}}, {"type": "image", "data": {"file": "photo"}},
                     {"type": "yuki_context", "data": {"platform": "qq"}})
    peer.quotes = False
    found = [(0, "file"), (1, "file")], (asks, ["/native/fixture"], digest(PDF))
    name = "the file of a quoted message that the service never had is read by its own ID"
    ctx.equal(name, (frame["action"], frame["params"], read(event)), ("get_msg", {"message_id": 999999904}, found))
    ctx.witness(FILES + "test_reply_uses_quoted_file_and_original_connection[observed]", name)

    name = "a card counts among a message's attachments, a face and the platform's note do not, and the quoted file is last"
    ctx.equal(name, read(mixed, 2), ([(0, "record"), (2, "image"), (3, "file")], found[1]))
    ctx.witness("tests/integration/test_inbound_media_index.py::"
                "test_original_audio_and_observed_reply_keep_real_attachment_slots", name)

    original = talk.say("time", "200", "Owner", file)
    talk.connect("101")
    # The other Bot heard the message as well, under its own number, and has the group from now on.
    talk.edit(("INSERT INTO event_locators(event_id,receiver,native_id) VALUES(?,?,'999999905')", (original, talk.stages["101"])))
    talk.pin(group, "101")
    asking = talk.say("time", "200", "Owner", {"type": "reply", "data": {"id": "999999905"}}, own, bot="101")
    name = "the file of a quoted message is read through the Bot that received it, though another one is asked"
    ctx.equal(name, (read(asking), talk.peers["101"].idle(0.1)), (found, True))
    ctx.witness(FILES + "test_reply_uses_quoted_file_and_original_connection[resolved]", name)
    talk.leave("101")


def uploads(ctx, shelf):
    """Somebody quotes a file Yuki sent: in private by its message number, in a group, where QQ gives an upload none, by
    the file ID the quote carries and never by its name."""
    talk = shelf.talk
    peer = talk.peers["100"]
    link = "SELECT state,target FROM event_reply_links WHERE event=?"

    def gives(event, key, *answers):
        """The turn of this message sends report.txt: the actions, and the event of what was sent."""
        execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
        talk.o.op("social", "bind-media", execution, talk.o.actor, key, "file", "report.txt", "fixtures/report.txt",
                  name="bind the file " + key)
        frames, _ = talk.send(execution, "send-" + key, {"file": {"artifact_id": key}}, *answers)
        return [action for action, _ in frames if action.startswith(("send_", "upload_"))], talk.o.rows(
            "SELECT d.event,s.locator,s.file_id FROM social_outbound s JOIN personal_deliveries d ON d.outbound=s.id"
            " WHERE s.namespace=?", execution)[0]

    sent = [gives(shelf.message(text("要文件")), "own-private-%d" % n) for n in range(2)]
    event, number, _ = sent[1][1]
    quoting = shelf.message({"type": "reply", "data": {"id": number}}, text("这个"))
    private = "a file sent in private is a message with a number, and a quote of the second names the second"
    ctx.equal(private, ([actions for actions, _ in sent], all(row[1] for _, row in sent), talk.o.rows(link, quoting)),
              ([["send_private_msg"]] * 2, True, [("linked", event)]))
    ctx.witness(QUOTED_FILE + "[private]", private)

    def quote(number, data):
        """A quote, in a group she only hears when spoken to, of a message of hers whose number nothing here knows."""
        peer.quotes = True
        talk.mid += 1
        native = talk.mid
        peer.send({"post_type": "message", "message_type": "group", "sub_type": "normal", "group_id": int(GROUPS["calm"]),
                   "self_id": 100, "user_id": 200, "message_id": native, "time": talk.epoch, "sender": {"nickname": "Owner"},
                   "message": [{"type": "reply", "data": {"id": str(number)}}, text("这个")]})
        frame = asked_for(peer)
        peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {
            "message_id": number, "sender": {"user_id": 100, "nickname": "Yuki"}, "message": [{"type": "file", "data": data}]}})
        event = talk.o.until(lambda: talk.event(native))[0][0]
        peer.quotes = False
        return talk.o.rows(link, event)[0], bool(talk.o.rows("SELECT 1 FROM accepted_sources WHERE event_id=?", event))

    sent = [gives(talk.say("calm", "200", "Owner", at("100"), text(" 要文件")), "own-group-%d" % n,
                  {"data": {"file_id": "/upload-%d" % n}}) for n in range(2)]
    (first, *_), (second, *_) = (row for _, row in sent)
    ids = "each upload to a group keeps the file ID it was answered with, and has no number"
    ctx.equal(ids, [(actions, row[1:]) for actions, row in sent],
              [(["upload_group_file"], (None, "/upload-%d" % n)) for n in range(2)])
    file = {"file": "report.txt", "name": "report.txt", "file_id": "/upload-1"}
    linked = quote(999999921, file)
    named = quote(999999922, {"file": "report.txt", "name": "report.txt"})
    talk.edit(("UPDATE social_outbound SET file_id='/upload-1' WHERE id=(SELECT outbound FROM personal_deliveries WHERE event=?)",
               (first,)))
    twice = quote(999999923, file)
    group = "a quote of an upload names it by its file ID and is said to her; a name names nothing, and one ID of two files neither"
    ctx.equal(group, (linked, named[0], twice[0]), ((("linked", second), True), ("external", None), ("ambiguous", None)))
    ctx.witness(QUOTED_FILE + "[group]", ids, group)
