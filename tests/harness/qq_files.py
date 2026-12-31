"""Files people send on QQ, read from the platform: by the ID and the conversation of the message that brought them, and
never by a name or a path of the gateway's machine."""
import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor

from tests.harness.skills import Site
from tests.harness.social_delivery import GROUPS, text

FILES = "tests/unit/test_onebot_file_download.py::"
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
        del self.site.asked[:]
        peer, asked = talk.peers["100"], []
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(talk.o.svc.command, "operator", "media", "pin", execution, talk.o.actor, str(event),
                                  str(item["attachment_index"]), "read-%d" % self.count, "read.bin", "file",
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
