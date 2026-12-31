"""A plugin of a store with several people, asked over its own connection to say what it asks the Host."""
import json
import sys

from tests.harness.json_file import read_json


def toml(value):
    if isinstance(value, dict):
        return "{%s}" % ",".join("%s=%s" % (json.dumps(name), toml(part)) for name, part in value.items())
    if isinstance(value, list):
        return "[%s]" % ",".join(map(toml, value))
    return json.dumps(value)


class Plugin:
    def __init__(self, ctx, o, name):
        self.ctx, self.o, self.name, self.sent, self.seen = ctx, o, name, 0, set()
        self.folder = ctx.working / name
        self.folder.mkdir()

    def declare(self, *, peer="aux-model", **more):
        """Install it for the next start."""
        declared = dict(id=self.name, namespace=self.name, program=sys.executable, args=[
            str(self.ctx.root / "tests/peers" / peer / "peer.py"), str(self.folder), str(self.ctx.root / "sdk/python")], **more)
        with (self.o.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write("\n[[plugins]]\n" + "".join("%s=%s\n" % (name, toml(value)) for name, value in declared.items()))

    def ready(self):
        """It runs, and has done with what was forgotten before."""
        self.o.until((self.folder / "ready.json").exists)
        self.o.until(lambda: not self.o.rows("SELECT 1 FROM owner_erasures WHERE owner=? AND proof IS NULL", self.name))

    def place(self, name, value):
        """A whole file at once: the peer reads it as soon as it is there."""
        part = self.folder / (name + ".tmp")
        part.write_text(json.dumps(value), encoding="utf-8")
        part.replace(part.with_suffix(".json"))

    def submit(self, method, **params):
        self.sent += 1
        self.place("job-%d" % self.sent, dict(method=method, params=params))
        return self.folder / ("reply-job-%d.json" % self.sent)

    def ask(self, method, **params):
        answer = self.submit(method, **params)
        self.o.until(answer.exists)
        return read_json(answer).get("result", "denied")

    def calls(self):
        """The calls the Host has made to it that were not there before."""
        before, self.seen = self.seen, set(self.folder.glob("call-*.json"))
        return self.seen - before

    def called(self):
        """The one new call the Host makes to it, by its handle."""
        found, = self.o.until(self.calls)
        return read_json(found)["params"]["handle"]

    def finish(self, handle, **data):
        self.place("finish-" + handle, dict(ok=True, data=data))
        self.o.until(lambda: self.o.rows("SELECT 1 FROM host_calls WHERE handle=? AND state<>'dispatched'", handle))
