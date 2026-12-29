"""CORE-074: the released Plugin Base 1.4 as its records give it, never the initialize-only preview index; both
SDKs generated from one IDL and stale the moment a schema changes without them; the released participation
plugin's conversations replayed through the released 1.4 SDKs; and one candidate over 1.4 generated for both
SDKs and handed over incrementally, its new capability refused wherever it is not declared; and on this
platform's released 1.4 Host process, each released plugin no record ran there, and the Host's own refusal of a
call its installation does not declare.

The checkout is asserted as it stands. Each counterexample is planted in a copy of the files the contract
reads, so it runs whatever the checkout holds. The released Host and plugin zips are fetched and verified by
ci/check.py before the case starts (ci/released_host.py); the case hashes each again before it runs it."""

import contextlib
import copy
import errno
import hashlib
import importlib
import importlib.util
import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
import zipfile
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.peers.base import released_cells as cells

FIXTURE = "tests/fixtures/CORE-074"
COMPAT = "release/compat"
# What a copy needs for the contract to judge it: the release records, the IDL and its generator, the SDKs,
# the two preview documents the taskbook pins, and the taskbook's pin of the extensions.
INPUTS = (COMPAT, "protocol/plugin", "sdk",
          "docs/taskbook/v4.1/audit/source/yuki-core-current/protocol-method-index.json",
          "docs/taskbook/v4.1/audit/source/yuki-extensions-current/contracts.lock",
          "docs/taskbook/v4.1/DELIVERY-MANIFEST.json")
# The minimal increment the round trip hands over: one method and one optional field, both in the IDL and in
# no release. Neither is promoted here: the card that owns each supplies its producer and consumer evidence.
SELECTION = {"forget.ack": {"new_method": True},
             "gateway.inbound": {"fields": [["params", "properties", "sender_profile"]]}}
INBOUND = {"source": "fixture", "sender": "fixture-user", "kind": "message", "segments": [], "accept": True}
TOOL = {"handle": "fixture-handle", "operation": "fixture", "parent": None, "ordinal": None, "revision": "1",
        "name": "fixture", "arguments": {}}
PLATFORMS = ("linux", "macos", "windows")
HERE = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}[platform.system()]
RUN = ("qualified", "replayed", "receipt")  # a cell some record ran on the released 1.4 Host
# The refusal on the released Host: one gateway.inbound call, sent by a peer with no SDK on a gateway connection
# that does not declare gateway.inbound, then on one that does, where the candidate's field and method follow it.
CALL = {"jsonrpc": "2.0", "id": 7, "method": "gateway.inbound",
        "params": dict(INBOUND, segments=[{"type": "text", "text": "fixture"}])}
REFUSAL = {"undeclared": (["gateway.send"], [CALL]),
           "declared": (["gateway.inbound", "gateway.send"],
                        [CALL, dict(CALL, id=8, params=dict(CALL["params"], sender_profile={"nickname": "n"})),
                         {"jsonrpc": "2.0", "id": 9, "method": "forget.ack",
                          "params": {"key": "fixture-key", "watermark": 1, "proof": "fixture-proof"}}])}
# The refusal's verdict when every frame it judges was sent as scripted and answered as the released Host answers.
VERDICT = {"undeclared": -32003, "declared": True, "field": -32003, "method": -32601}
# One side of the feature handshake: no declarations or grants, so only the features its SDK offers differ.
BINDING = {"namespace": "fixture.feature", "grants": [], "manifest_revision": "fixture-revision", "declarations": []}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def dump(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def load(root):
    sys.path.insert(0, str(root / "ci"))
    spec = importlib.util.spec_from_file_location("stable_contract", root / "ci/stable_contract.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def copy_inputs(root, target):
    for relative in INPUTS:
        source, destination = root / relative, target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, ignore=shutil.ignore_patterns("target", "__pycache__", "._*"))
        else:
            shutil.copyfile(source, destination)
    return target


class Planter:
    """Fresh copies of the checkout's contract inputs, one per counterexample. Each counterexample is judged
    before the next is planted, so a new copy replaces the last one on disk."""

    def __init__(self, ctx):
        self.base = copy_inputs(ctx.root, ctx.working / "inputs")
        self.count = 0
        self.last = None

    def copy(self):
        if self.last:
            shutil.rmtree(self.last)
        self.count += 1
        self.last = self.base.parent / f"planted-{self.count}"
        shutil.copytree(self.base, self.last)
        return self.last


def rules(problems):
    return {rule for rule, _ in problems}


def forge(root, release, name, data):
    """Write data as a released record and rewrite every digest that names it, as a forger would: the
    release index, the release's SHA256SUMS, and for a manifest its receipt."""
    folder = root / COMPAT / release
    (folder / name).write_bytes(data)
    if name == "manifest.json" and (folder / "release-receipt.json").is_file():
        receipt = read(folder / "release-receipt.json")
        entry = receipt["assets"]["manifest.json"]
        receipt["assets"]["manifest.json"] = dict(entry, sha256=sha(data)) if isinstance(entry, dict) else sha(data)
        forge(root, release, "release-receipt.json", dump(receipt))
    sums = folder / "SHA256SUMS"
    sums.write_bytes(b"".join((sha(data) + "  " + name).encode() + b"\n" if line.endswith(b"  " + name.encode())
                              else line + b"\n" for line in sums.read_bytes().splitlines()))
    index = read(root / COMPAT / "releases.json")
    index["core"]["releases"][release]["assets"][name] = {"size": len(data), "sha256": sha(data)}
    index["core"]["releases"][release]["assets"]["SHA256SUMS"] = {"size": sums.stat().st_size,
                                                                  "sha256": sha(sums.read_bytes())}
    (root / COMPAT / "releases.json").write_bytes(dump(index))


def resign(root, release, key):
    """Sign release's SHA256SUMS again with key, as a forger holding another key would, and record the new
    signature's digest in the release index."""
    folder = root / COMPAT / release
    (folder / "SHA256SUMS.sig").unlink()
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "yuki-plugin-base-release",
                    str(folder / "SHA256SUMS")], check=True, capture_output=True, timeout=30)
    data = (folder / "SHA256SUMS.sig").read_bytes()
    index = read(root / COMPAT / "releases.json")
    index["core"]["releases"][release]["assets"]["SHA256SUMS.sig"] = {"size": len(data), "sha256": sha(data)}
    (root / COMPAT / "releases.json").write_bytes(dump(index))


def other_key(ctx):
    key = ctx.working / "other-signer"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "other-signer", "-f", str(key)],
                       check=True, capture_output=True, timeout=30)
    return key


def forger_signs(ctx, sc, root, release):
    """Sign release again as a forger holding a key the check is told to trust: its receipt and signer.pub name
    that key and SHA256SUMS carries its signature. What the check then finds, so each rule past the signature
    answers for itself."""
    key = other_key(ctx)
    public = key.with_suffix(".pub").read_bytes()
    if (root / COMPAT / release / "release-receipt.json").is_file():
        receipt = read(root / COMPAT / release / "release-receipt.json")
        receipt["signer"]["pubkey_sha256"] = sha(public)
        forge(root, release, "release-receipt.json", dump(receipt))
    forge(root, release, "signer.pub", public)
    resign(root, release, key)
    version = release.removeprefix("plugin-base-v")
    saved = sc.SIGNERS[version]
    sc.SIGNERS[version] = sha(public)
    try:
        return sc.check(root)
    finally:
        sc.SIGNERS[version] = saved


def checkout_bytes(root, paths, autocrlf):
    """Each path's bytes as a checkout with core.autocrlf set to autocrlf writes them, from the index."""
    return {path: subprocess.run(["git", "-c", "core.autocrlf=" + autocrlf, "cat-file", "--filters", ":" + path],
                                 cwd=root, check=True, capture_output=True, timeout=30).stdout for path in paths}


def under(path, folders):
    return any(path == folder or path.startswith(folder + "/") for folder in folders)


def snapshot_differences(root, recorded):
    """The contract inputs the sending checkout's snapshot recorded, and where root parts from them: a path on one
    side only, or a file whose digest is not the recorded one. The Markdown and what a run leaves beside the inputs
    (target, __pycache__, AppleDouble files) are left out, as copy_inputs() leaves them out."""
    def kept(path):
        relative = path.relative_to(root)
        return not ({"target", "__pycache__"} & set(relative.parts) or path.name.startswith("._")
                    or path.name.endswith(".md"))
    present = {path.relative_to(root).as_posix() for relative in INPUTS
               for path in ([root / relative] if (root / relative).is_file() else (root / relative).rglob("*"))
               if path.is_file() and kept(path)}
    expected = {path for path in recorded if under(path, INPUTS) and not path.endswith(".md")}
    return expected, sorted((present ^ expected) | {path for path in present & expected
                                                    if sha((root / path).read_bytes()) != recorded[path]})


def registry_crates(lock):
    """The registry packages a Cargo.lock pins, by source, name, version and checksum."""
    return {(package["source"], package["name"], package["version"], package.get("checksum"))
            for package in tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
            if package.get("source", "").startswith(("registry+", "sparse+"))}


def answered(rows, frame, direction="from_plugin"):
    """The reply to frame, sent exactly so in direction: the first frame the other side sends after it with its id
    and no method. None when rows hold no such frame sent that way, or no reply to it."""
    other = "from_host" if direction == "from_plugin" else "from_plugin"
    for number, row in enumerate(rows):
        if row["direction"] == direction and row["frame"] == frame:
            return next((later["frame"] for later in rows[number + 1:] if later["direction"] == other
                         and "method" not in later["frame"] and later["frame"].get("id") == frame.get("id")), None)
    return None


def refusal_verdict(seen):
    """What the refusal's assertions judge in the frames of its two connections, each reply paired with the exact
    frame it answers: the undeclared call's error code, the declared call's acceptance, and the error codes of the
    candidate's field and of its method on the declared connection."""
    undeclared, declared = seen.get("undeclared", []), seen.get("declared", [])
    call, field, method = REFUSAL["declared"][1]

    def code(reply):
        return ((reply or {}).get("error") or {}).get("code")
    return {"undeclared": code(answered(undeclared, call)),
            "declared": ((answered(declared, call) or {}).get("result") or {}).get("accepted"),
            "field": code(answered(declared, field)), "method": code(answered(declared, method))}


# What the candidate's two requests on the declared connection are sent to cause, the only problems the refusal's
# frames may show: request 8's field and request 9's method, which the 1.4 contract lacks.
EXCUSED = {8: "gateway.inbound: $.sender_profile: is a field the contract does not declare",
           9: "forget.ack is not in the contract"}


def refusal_problems(sc, seen, methods, handshake):
    """What the 1.4 contract refuses in any frame of the refusal's two connections, the Host's replies included, as
    (label, frame number, why): all but the one problem each of the candidate's two requests is sent to cause."""
    problems = []
    for label in REFUSAL:
        rows = seen.get(label, [])
        for number, why in sc.frame_problems(rows, methods, handshake):
            frame = rows[number]["frame"]
            if not (label == "declared" and rows[number]["direction"] == "from_plugin" and isinstance(frame, dict)
                    and EXCUSED.get(frame.get("id")) == why):
                problems.append((label, number, why))
    return problems


def holds(value, part):
    """Whether part is value or sits at any depth inside it."""
    if value == part:
        return True
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return any(holds(child, part) for child in children)


def handed_back(models, answer):
    """Whether the main model's second request carries web-fetch's answer back to it: a tool message for the call
    the first reply made, fetch-1, whose content holds the data the plugin answered."""
    data = (answer.get("result") or {}).get("data")
    messages = (models[1].get("messages") if len(models) >= 2 else None) or []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "tool" and message.get("tool_call_id") == "fetch-1":
            try:
                content = json.loads(message.get("content"))
            except (TypeError, ValueError):
                content = message.get("content")
            if data and holds(content, data):
                return True
    return False


def raised(action):
    """The exception action raises, an interruption included, or None."""
    try:
        action()
    except BaseException as error:  # noqa: BLE001 - what stops it is the outcome judged
        return error
    return None


@contextlib.contextmanager
def patched(module, **values):
    """module's attributes set to values for the block, then put back."""
    saved = {name: getattr(module, name) for name in values}
    for name, value in values.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


class Served:
    """A fake of what released_host.urlopen() gives for one release asset: blocks, each after delay seconds, then
    failure raised if one is given; geturl() names where its redirects landed."""

    def __init__(self, blocks, landed, failure=None, delay=0.0):
        self.blocks, self.landed, self.failure, self.delay = list(blocks), landed, failure, delay

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self.landed

    def read1(self, size):
        time.sleep(self.delay)
        if self.blocks:
            return self.blocks.pop(0)
        if self.failure:
            raise self.failure
        return b""


class Clock:
    """A fake of released_host's clock: monotonic() is the moment the fake response last set."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class Timed(Served):
    """A fake response whose blocks, the empty one that ends it included, each come at a set moment of clock."""

    def __init__(self, timed, landed, clock):
        super().__init__([], landed)
        self.timed, self.clock = list(timed), clock

    def read1(self, size):
        self.clock.now, block = self.timed.pop(0)
        return block


class Stalling(BaseHTTPRequestHandler):
    """A release host whose redirect never ends: a 302 whose body comes one byte at a time, each well inside a read's
    timeout, until the client goes."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", "/next")
        self.send_header("Content-Length", "100000")
        self.end_headers()
        try:
            for _ in range(100000):
                self.wfile.write(b"x")
                self.wfile.flush()
                self.server.trickled += 1
                time.sleep(0.2)
        except OSError:
            pass


def forge_extension(root, path, data):
    index = read(root / COMPAT / "releases.json")
    (root / COMPAT / "extensions" / path).write_bytes(data)
    index["extensions"]["files"][path] = {"blob": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(),
                                          "sha256": sha(data)}
    (root / COMPAT / "releases.json").write_bytes(dump(index))


def edit_json(path, change):
    value = read(path)
    change(value)
    path.write_bytes(dump(value))


def regenerate(sc, root):
    """Write both SDKs as protocol/plugin/generate.py makes them from root's IDL, as a developer would."""
    for path, data in sc.generator(root).generate(root).items():
        path.write_bytes(data)


def qualified(record, producer, consumer):
    """record as a card would promote it, on these two witness entries."""
    value = copy.deepcopy(record)
    value["status"] = "qualified"
    value["promotion"] = {"producer_measurement": producer, "consumer_witness": consumer}
    return value


def witness(folder, record, kind, changes=None):
    """A witness document for record's candidate under folder, as the card owning the capability would write it,
    with changes over the conforming one: its promotion entry. A fixture of the checker's rules, never evidence."""
    value = {"kind": kind, "status": "PASS", "candidate_surface_sha256": record["candidate"]["surface_sha256"],
             "handshake_sha256": record["candidate"]["handshake_sha256"],
             "host": {"sha256": "5" * 64, "surface_sha256": record["candidate"]["surface_sha256"]},
             "sdks": copy.deepcopy(record["sdks"]),
             "consumer": {"id": "fixture-consumer", "package_sha256": "6" * 64}, **(changes or {})}
    data = dump(value)
    folder.mkdir(exist_ok=True)
    name = f"{kind}-{sha(data)[:12]}.json"
    (folder / name).write_bytes(data)
    return {"status": "verified", "path": name, "sha256": sha(data)}


def portable(text):
    return text.replace(str(Path.home()), "{home}")


def rust_build(ctx, crate, label):
    """Build probe.rs as an example of the Rust SDK at crate, offline in the controlled target, and keep the
    executable apart: every crate's probe lands at one path of the shared target. Returns it and the build."""
    sys.path.insert(0, str(ctx.root / "ci"))
    from contract import rust_env
    (crate / "examples").mkdir(exist_ok=True)
    shutil.copyfile(ctx.root / FIXTURE / "probe.rs", crate / "examples/probe.rs")
    # The target is shared, and cargo fingerprints a root crate by its name and version, not by its folder, and
    # trusts its sources' dates: two crates of one name and version share one build, the candidate's passing for the
    # featured crate's. Named after the digest of every file it holds, each crate builds from its own sources,
    # whatever their dates; its library keeps the name probe.rs uses.
    digest = hashlib.sha256()
    for path in sorted(path for path in crate.rglob("*") if path.is_file()):
        digest.update(f"{path.relative_to(crate).as_posix()}\0{sha(path.read_bytes())}\n".encode())
    package = f'name = "yuki-plugin-sdk-probe-{digest.hexdigest()[:16]}"\n'
    for name in ("Cargo.toml", "Cargo.lock"):
        text = (crate / name).read_text(encoding="utf-8")
        if text.count('name = "yuki-plugin-sdk"\n') != 1:
            raise ValueError(f"the {label} Rust SDK's {name} does not name its package once")
        (crate / name).write_text(text.replace('name = "yuki-plugin-sdk"\n', package), encoding="utf-8", newline="\n")
    named = "\n[lib]\n" in (crate / "Cargo.toml").read_text(encoding="utf-8")
    with (crate / "Cargo.toml").open("a", encoding="utf-8", newline="\n") as manifest:
        manifest.write(("" if named else '\n[lib]\nname = "yuki_plugin_sdk"\n')
                       + '\n[[example]]\nname = "probe"\npath = "examples/probe.rs"\n')
    command = ["cargo", "build", "--locked", "--offline", "--manifest-path", str(crate / "Cargo.toml"),
               "--example", "probe", "--message-format=json-render-diagnostics"]
    built = subprocess.run(command, env=rust_env(), capture_output=True, timeout=1500)
    (ctx.output / f"{label}-cargo.txt").write_text(portable(built.stderr.decode("utf-8", "replace")), encoding="utf-8")
    ctx.equal(f"the {label} Rust SDK builds offline with the probe, its lock unchanged", built.returncode, 0)
    executables = [message["executable"] for message in map(json.loads, built.stdout.decode().splitlines())
                   if message.get("reason") == "compiler-artifact" and message["target"]["name"] == "probe"
                   and message.get("executable")]
    kept = ctx.working / ("probe-" + label.replace(" ", "-") + Path(executables[-1]).suffix)
    shutil.copy2(executables[-1], kept)
    return kept, {"command": [portable(part) for part in command], "exit_code": built.returncode}


def rust_run(ctx, executable, steps, label):
    """Put steps to a probe rust_build() kept: each decision it prints, in order."""
    ran = subprocess.run([str(executable)], input=json.dumps(steps).encode(), capture_output=True, timeout=300)
    ctx.equal(f"the {label} Rust probe answers every step", ran.returncode, 0)
    return [json.loads(line) for line in ran.stdout.splitlines()]


def rust_probe(ctx, crate, steps, label):
    """rust_build() then rust_run(): the decisions, the build, and the kept executable."""
    executable, build = rust_build(ctx, crate, label)
    return rust_run(ctx, executable, steps, label), build, executable


def python_probe(ctx, sdk, steps, label):
    """Put steps to the Python SDK whose yuki_plugin_sdk package sits in sdk: each decision, in order."""
    environment = dict(os.environ, PYTHONPATH=str(sdk), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    ran = subprocess.run([sys.executable, "-P", str(ctx.root / FIXTURE / "probe.py")], input=json.dumps(steps).encode(),
                         capture_output=True, env=environment, timeout=300)
    ctx.equal(f"the {label} Python probe answers every step", ran.returncode, 0)
    return [json.loads(line) for line in ran.stdout.splitlines()]


def same_decisions(rust, python):
    keep = ("ok", "kind", "method", "frame")
    return len(rust) == len(python) and all({k: r.get(k) for k in keep} == {k: p.get(k) for k in keep}
                                            for r, p in zip(rust, python))


def released_host(ctx, lock, plugins):
    """Run on the released 1.4 Host of this platform what no record ran there: each released plugin pending in the
    lock, and the refusal. ci/check.py fetched the Host and the plugin zips and verified them before the loopback
    guard (ci/released_host.py); each is hashed again here and runs only if it is the lock's bytes. Returns what
    was seen, for prove_released_host() to judge; nothing here asserts."""
    stable = lock["stable"]
    pending = [p for p in plugins if p["on_latest"][HERE]["status"] not in RUN]
    named = os.environ.get("YUKI_RELEASED_HOST")
    if not named:
        reason = "pending: ci/check.py fetched no released 1.4 Host for this run (ci/checks.json: released_host)"
        return {"platform": HERE, "plugins": {p["tag"]: {"status": "pending", "reason": reason} for p in pending},
                "refusal": {"status": "pending", "reason": reason}}
    inputs = json.loads(Path(named).read_bytes())
    binary = Path(inputs["host"]["path"])
    seen = {"platform": HERE, "network": cells.NETWORK,
            "host": {"sha256": sha(binary.read_bytes()), "target": inputs["host"]["target"],
                     "package": inputs["host"]["package"], "emulation": inputs["host"].get("emulation")},
            "plugins": {}}
    if seen["host"]["sha256"] != stable["packages"]["host-" + HERE]["sha256"]:
        seen["refusal"] = {"status": "not run: the Host is not the locked one"}
        return seen
    admitted = {}
    for number, plugin in enumerate(pending):
        data = Path(inputs["plugins"][plugin["tag"]]["path"]).read_bytes()
        found = seen["plugins"][plugin["tag"]] = {"package_sha256": sha(data), "host_sha256": seen["host"]["sha256"]}
        if found["package_sha256"] != plugin["on_latest"][HERE]["package_sha256"]:
            found["status"] = "not run: the zip is not the released one"
            continue
        work = ctx.working / f"c{number}"
        (work / "package").mkdir(parents=True)
        pinned = (ctx.root / COMPAT / "extensions/releases" / plugin["id"] / plugin["version"]
                  / "plugin.toml").read_bytes()
        try:  # the bytes just hashed, and nothing else, are admitted and unpacked
            unpacked = cells.admit(data, pinned, work / "package")
        except ValueError as error:
            found["status"] = f"not run: {error}"
            continue
        found["manifest"] = unpacked[0]
        admitted[plugin["tag"]] = plugin, unpacked, work
    if seen["host"]["emulation"]:
        # Under qemu nothing starts before the arm64 guest's loader has resolved every executable's libraries.
        try:
            seen["host"]["libraries"] = importlib.import_module("released_host").linked(
                ctx.root, seen["host"]["emulation"], [binary, *(unpacked[1] for _, unpacked, _ in admitted.values())])
        except ValueError as error:
            seen["host"]["libraries"] = {"refused": str(error)}
            for tag in admitted:
                seen["plugins"][tag]["status"] = f"not run: {error}"
            seen["refusal"] = {"status": f"not run: {error}"}
            return seen
    described = subprocess.run(cells.confined([str(binary), "plugin-surface"]), capture_output=True, timeout=60)
    seen["host"]["plugin_surface"] = json.loads(described.stdout) if described.returncode == 0 else None
    folder = ctx.output / "released-host"
    for tag, (plugin, unpacked, work) in admitted.items():
        found = seen["plugins"][tag]
        try:
            found.update(cells.run_cell(binary, unpacked, folder / plugin["id"], work, os.environ),
                         transcript=f"released-host/{plugin['id']}/transcript.jsonl")
        except Exception as error:  # noqa: BLE001 - what stopped the run is the evidence
            found.update(status="failed", error=f"{type(error).__name__}: {error}")
    try:
        seen["refusal"] = {"frames": REFUSAL, "seen": cells.refusal(
            binary, ctx.root / FIXTURE / "raw_peer.py", {label: frames for label, (_, frames) in REFUSAL.items()},
            folder / "refusal", ctx.working / "r", os.environ, [(label, grants) for label, (grants, _) in REFUSAL.items()],
            CALL["params"]["sender"])}
    except Exception as error:  # noqa: BLE001
        seen["refusal"] = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
    return seen


def prove_released_host(ctx, sc, seen, lock, plugins, methods, handshake):
    """Judge what released_host() ran, marking each cell and the refusal once its assertions pass."""
    stable = lock["stable"]
    ctx.equal("the Host this check runs is, byte for byte, the released 1.4 Host its signed manifest names for this "
              "platform", seen.get("host", {}).get("sha256"), stable["packages"]["host-" + HERE]["sha256"])
    if seen["host"].get("emulation"):
        admitted = [found["manifest"]["program"] + cells.EXECUTABLE for found in seen["plugins"].values()
                    if "manifest" in found]
        ctx.equal("under emulation the arm64 guest's own loader resolves the libraries of the released Host and of "
                  "every released plugin admitted, before any of them starts",
                  (seen["host"].get("libraries") or {}).get("resolved"), ["yuki-core", *admitted])
    described = seen["host"].get("plugin_surface") or {}
    ctx.equal("the released Host describes the locked 1.4: its version, surface, initialize contract and methods",
              [described.get(k) for k in ("version", "surface_sha256", "handshake_sha256", "methods")],
              [stable["version"], stable["surface_sha256"], stable["handshake_sha256"],
               sorted(["initialize", *stable["methods"]])])
    for plugin in plugins:
        found = seen["plugins"].get(plugin["tag"])
        if found is None:
            continue
        tag, committed = plugin["tag"], tomllib.loads((ctx.root / COMPAT / "extensions/releases" / plugin["id"]
                                                       / plugin["version"] / "plugin.toml").read_text(encoding="utf-8"))
        ctx.check(f"{tag}: the zip run here is the one its release published for this platform, and its plugin.toml "
                  "the one at the extensions pin", found["package_sha256"] == plugin["on_latest"][HERE]["package_sha256"]
                  and found.get("manifest") == committed)
        starts, rows = found.get("starts", []), found.get("rows", [])
        ctx.check(f"{tag}: the released 1.4 Host starts the released plugin and has it online, and again after a "
                  "cold restart", len(starts) == 2 and all(starts) and starts[0]["generation"] != starts[1]["generation"])
        ctx.equal(f"{tag}: at both starts the Host negotiates exactly the 1.4 methods the plugin's grants open",
                  cells.negotiated(rows), [sorted(["initialize", *plugin["methods"]])] * 2)
        ctx.equal(f"{tag}: every frame between the released plugin and the released Host conforms to the 1.4 lock",
                  (bool(rows), sc.frame_problems(rows, methods, handshake)), (True, []))
        if plugin["id"] == "telegram":
            taken = [((answered(rows, row["frame"]) or {}).get("result") or {}).get("accepted") for row in rows
                     if row["direction"] == "from_plugin" and row["frame"].get("method") == "gateway.inbound"]
            ctx.check(f"{tag}: its one update reaches the Host once, accepted, and the cold restart resumes past it",
                      taken == [True] and found["resumed_at"] == 42 and found["faults"] == [])
        if plugin["id"] == "web-fetch":
            calls = [row["frame"] for row in rows
                     if row["direction"] == "from_host" and row["frame"].get("method") == "tool.call"]
            answer = (answered(rows, calls[0], "from_host") or {}) if len(calls) == 1 else {}
            data = (answer.get("result") or {}).get("data") or {}
            models = found.pop("model_requests", [])
            found["business"] = {"calls": calls, "reply": answer, "proxied": found.get("proxied"),
                                 "model_requests": len(models),
                                 "handed_back": [m for m in (models[1:2] or [{}])[0].get("messages", [])
                                                 if isinstance(m, dict) and m.get("role") == "tool"]}
            ctx.check(f"{tag}: the released Host sends it one tool.call for web_fetch of the fixed document, it "
                      "answers with the document's bytes read through the loopback proxy, and the Host hands them on "
                      "to the model",
                      len(calls) == 1 and calls[0]["params"].get("name") == "web_fetch"
                      and calls[0]["params"].get("arguments") == {"url": cells.DOCUMENT}
                      and (answer.get("result") or {}).get("ok") is True
                      and [data.get(k) for k in ("state", "status", "source")] == ["read", 200, cells.DOCUMENT]
                      and data.get("original_hex") == cells.PAGE.hex() and found.get("proxied") == cells.PROXIED
                      and handed_back(models, answer))
            ctx.check(f"{tag}: two model requests whose conversations are empty do not pass for the Host handing the "
                      "answer back", not handed_back([{"messages": []}, {"messages": []}], answer))
        if plugin["id"] == "memory-maintenance":
            audits = [row["frame"] for row in rows
                      if row["direction"] == "from_plugin" and row["frame"].get("method") == "maintenance.audit"]
            answer = (answered(rows, audits[0]) or {}) if len(audits) == 1 else {}
            audit, report = answer.get("result") or {}, found.get("report") or {}
            found["business"] = {"scope": found.get("scope"), "job": cells.JOB, "calls": audits, "reply": answer,
                                 "report": report}
            ctx.check(f"{tag}: one scan job under a scope that allows maintenance.audit only has it call "
                      "maintenance.audit with the job's scope and purpose, the released Host answer with the audit, "
                      "and the job report completed with that audit",
                      (found.get("scope") or {}).get("methods") == ["maintenance.audit"] and len(audits) == 1
                      and {k: audits[0]["params"].get(k) for k in ("scope", "purpose")}
                      == {k: cells.JOB[k] for k in ("scope", "purpose")}
                      and "result" in answer and audit.get("paid_calls") == 0 and isinstance(audit.get("items"), list)
                      and report.get("state") == "completed" and (report.get("result") or {}).get("audit") == audit)
        found["status"] = "PASS"
    refusal = seen["refusal"]
    rows = refusal.get("seen", {})
    undeclared, declared = rows.get("undeclared", []), rows.get("declared", [])
    call = REFUSAL["undeclared"][1][0]
    opened = {label: [sorted(["initialize", *(m for m, s in methods.items() if s["grant"] in grants)])]
              for label, (grants, _) in REFUSAL.items()}
    ctx.equal("the released Host negotiates gateway.inbound only for the installation that declares it",
              (cells.negotiated(undeclared), cells.negotiated(declared)), (opened["undeclared"], opened["declared"]))
    verdict = refusal["verdict"] = refusal_verdict(rows)
    ctx.check("a released 1.4 Host process refuses a plugin's call while its declaration is missing and takes the "
              "same frame once it is declared",
              (verdict["undeclared"], verdict["declared"]) == (VERDICT["undeclared"], VERDICT["declared"])
              and methods[call["method"]]["direction"] == "plugin_to_host"
              and refusal_problems(sc, rows, methods, handshake) == [])

    def planted(changes):
        """The refusal's frames with each declared-connection frame keyed (direction, id) in changes rewritten."""
        return {label: [dict(row, frame=changes[(row["direction"], row["frame"].get("id"))](copy.deepcopy(row["frame"])))
                        if label == "declared" and (row["direction"], row["frame"].get("id")) in changes else row
                        for row in frames] for label, frames in rows.items()}

    def unwrapped(frame):
        frame.pop("jsonrpc", None)
        return frame

    def widened(frame):
        frame["params"]["planted_field"] = "fixture"
        return frame

    broken = {"the Host's replies to 8 and 9 without jsonrpc": {("from_host", 8): unwrapped, ("from_host", 9): unwrapped},
              "the Host's reply to 8 without jsonrpc": {("from_host", 8): unwrapped},
              "the Host's reply to 9 without jsonrpc": {("from_host", 9): unwrapped},
              "request 9 without jsonrpc": {("from_plugin", 9): unwrapped},
              "request 8 carrying a field besides the candidate's": {("from_plugin", 8): widened}}
    ctx.equal("every frame of the refusal's two connections, the Host's replies to the candidate's two requests "
              "included, keeps the JSON-RPC 2.0 envelope and the 1.4 contract, those requests excused only the error "
              "each is sent to cause: any other problem turns the refusal red",
              {label: bool(refusal_problems(sc, planted(changes), methods, handshake)) for label, changes in broken.items()},
              {label: True for label in broken})
    ctx.equal("on the declared connection the released Host still refuses the candidate's field, and the candidate's "
              "method by name", (verdict["field"], verdict["method"]), (VERDICT["field"], VERDICT["method"]))
    unsent = {}
    for label, number in (("undeclared", 7), ("declared", 7), ("declared", 8), ("declared", 9)):
        cut = dict(rows, **{label: [row for row in rows.get(label, []) if not (row["direction"] == "from_plugin"
                                                                               and row["frame"].get("id") == number)]})
        unsent[f"{label} {number} never sent"] = refusal_verdict(cut) != VERDICT
    other = dict(rows, declared=[dict(row, frame=dict(row["frame"], params=CALL["params"]))
                                 if row["direction"] == "from_plugin" and row["frame"].get("id") == 8 else row
                                 for row in declared])
    unsent["declared 8 sent without the field"] = refusal_verdict(other) != VERDICT
    ctx.equal("the refusal's verdict pairs each reply with the exact frame it answers: a transcript missing a frame it "
              "judges, or holding it with other params, turns it red", unsent, {label: True for label in unsent})
    refusal["status"] = "verified"


def prove_fetching(ctx, root):
    """ci/released_host.py's own rules, against fakes of the network, the guest and the disk: which hops a release
    download may take, its one deadline, what a download stopped short leaves, where the fetched bytes live and how
    they go, and what Linux checks before the first download."""
    rh = importlib.import_module("released_host")
    sc = rh.sc
    core = rh.url(sc.CORE, sc.tag(sc.LATEST), "SHA256SUMS")
    hops = [core, rh.url(sc.EXTENSIONS, "plugin/web-fetch/v0.1.0", "SHA256SUMS"),
            "https://release-assets.githubusercontent.com/github-production-release-asset/1/2?sp=r&sig=x",
            "https://objects.githubusercontent.com/github-production-release-asset-2e65be/1/2?X-Amz-Signature=x"]
    off = ["http://github.com/Institute-of-Agent-Life/yuki-core/releases/download/plugin-base-v1.4.0/SHA256SUMS",
           "https://github.com/Institute-of-Agent-Life/yuki-core/archive/refs/heads/main.zip",
           "https://github.com/Institute-of-Agent-Life/yuki-core/releases/download/../../../other/x",
           "https://github.com/someone/yuki-core/releases/download/plugin-base-v1.4.0/SHA256SUMS",
           "https://github.com:8443/Institute-of-Agent-Life/yuki-core/releases/download/plugin-base-v1.4.0/SHA256SUMS",
           "https://user@github.com/Institute-of-Agent-Life/yuki-core/releases/download/plugin-base-v1.4.0/SHA256SUMS",
           "http://release-assets.githubusercontent.com/github-production-release-asset/1/2",
           "https://release-assets.githubusercontent.com.example.net/1/2",
           "https://raw.githubusercontent.com/Institute-of-Agent-Life/yuki-core/main/README.md",
           "https://example.com/github-production-release-asset/1/2"]
    request = urllib.request.Request(core)
    followed = [rh.Hops().redirect_request(request, None, 302, "Found", {}, hop).full_url for hop in hops]
    stopped = [isinstance(raised(lambda hop=hop: rh.Hops().redirect_request(request, None, 302, "Found", {}, hop)),
                          sc.Refused) for hop in off]
    ctx.equal("a release download goes only over HTTPS to GitHub's release downloads of yuki-core and yuki-extensions "
              "and the release-asset hosts they redirect to, each hop checked before it is followed",
              ([rh.allowed(hop) for hop in hops], followed, [rh.allowed(hop) for hop in off], stopped),
              ([True] * len(hops), hops, [False] * len(off), [True] * len(off)))

    folder = ctx.working / "fetching"
    folder.mkdir()
    body = b"released bytes\n" * 4
    asset, landed, calls = rh.url(sc.CORE, sc.tag(sc.LATEST), "fixture.zip"), hops[2], []

    def serving(response):
        def urlopen(address, timeout):
            calls.append((address, timeout))
            return response
        return urlopen

    def fetch(name, response, deadline=None):
        path = folder / name
        with patched(rh, urlopen=serving(response)):
            error = raised(lambda: rh.download(asset, path, len(body), sha(body), deadline or time.monotonic() + 60))
        return error, path.exists()

    outcomes = {"interrupted": fetch("interrupted", Served([body[:8]], landed, KeyboardInterrupt())),
                "broken off": fetch("broken", Served([body[:8]], landed, ConnectionResetError("reset"))),
                "oversized": fetch("oversized", Served([body, b"x"], landed)),
                "short": fetch("short", Served([body[:8]], landed)),
                "landing off GitHub's release hosts": fetch("landed", Served([body], "https://example.com/x")),
                "past its deadline": fetch("slow", Served([body[i:i + 4] for i in range(0, len(body), 4)], landed,
                                                          delay=0.1), time.monotonic() + 0.25)}
    ctx.equal("a release download interrupted, broken off, oversized, short, landing off GitHub's release hosts or "
              "past its deadline is stopped and leaves no partial file behind",
              {label: (type(error).__name__, getattr(error, "rule", None), left)
               for label, (error, left) in outcomes.items()},
              {"interrupted": ("KeyboardInterrupt", None, False), "broken off": ("ConnectionResetError", None, False),
               "oversized": ("Refused", "download", False), "short": ("Refused", "download", False),
               "landing off GitHub's release hosts": ("Refused", "download", False),
               "past its deadline": ("Refused", "deadline", False)})
    calls.clear()
    late = fetch("late", Served([body], landed), time.monotonic() - 1)
    whole = fetch("whole", Served([body], landed), time.monotonic() + 5)
    ctx.check("a release download is refused before its request once the acquire's deadline has passed, and each "
              "request's timeout fits in the time left",
              getattr(late[0], "rule", None) == "deadline" and whole == (None, True) and len(calls) == 1
              and 0 < calls[0][1] <= 5 and (folder / "whole").read_bytes() == body)
    (folder / "taken").write_bytes(b"another's bytes")
    taken = fetch("taken", Served([body], landed))
    ctx.check("a release download into a file that is already there is refused and leaves that file as it was",
              isinstance(taken[0], FileExistsError) and (folder / "taken").read_bytes() == b"another's bytes")

    clock = Clock()
    with patched(rh, urlopen=serving(Timed([(4, body), (5.25, b"")], landed, clock)), time=clock):
        ended = raised(lambda: rh.download(asset, folder / "late-end", len(body), sha(body), 5))
    ctx.check("a release download whose last byte comes before the deadline but whose end comes after it is refused, "
              "and leaves no partial file", getattr(ended, "rule", None) == "deadline"
              and not (folder / "late-end").exists())

    tmpdir = Path(os.environ["TMPDIR"]).resolve()
    reports, held = [], {}

    def child(name, body):
        """A stand-in for the fetch's child process, as a script: what it does in the folder it is given."""
        script = ctx.working / f"child-{name}.py"
        script.write_text("import json, pathlib, sys, time\nout = pathlib.Path(sys.argv[1])\nout.mkdir()\n"
                          "(out / 'partial.zip').write_bytes(b'part')\n" + body + "\n", encoding="utf-8")
        return lambda out, seconds: [sys.executable, str(script), str(out)]

    def run_in(label, command, failure=None, seconds=60, **patches):
        with patched(rh, child=command, **patches):
            with rh.fetched(root, time.monotonic() + seconds, reports.append) as (named, inputs):
                held[label] = named.parent
                held[label + " inputs"] = (read(named) == inputs == {"platform": "fixture"}
                                           and (named.parent / "bytes/partial.zip").is_file())
                if failure:
                    raise failure

    def staged():
        return sorted(path.name for path in tmpdir.glob("released-host-*"))

    fetches = child("fetches", "print(json.dumps({'platform': 'fixture'}))")
    before = staged()
    outcomes = {"passed": raised(lambda: run_in("passed", fetches)),
                "failed": raised(lambda: run_in("failed", fetches, LookupError("the case failed"))),
                "interrupted": raised(lambda: run_in("interrupted", fetches, KeyboardInterrupt())),
                "fetch failed": raised(lambda: run_in("fetch failed", child("fails", "sys.exit('fixture: failed')")))}
    ctx.equal("the released bytes are fetched by a child process into a new folder made in the controlled TMPDIR by "
              "name, and it goes when the run ends, whether the run passed, failed or was interrupted, or the fetch "
              "itself failed",
              ({label: (type(error).__name__ if error else None, getattr(error, "rule", None))
                for label, error in outcomes.items()},
               held.get("passed") is not None and held["passed"].parent.resolve() == tmpdir, held.get("passed inputs"),
               reports, staged() == before),
              ({"passed": (None, None), "failed": ("LookupError", None), "interrupted": ("KeyboardInterrupt", None),
                "fetch failed": ("Refused", "fetch")}, True, True, [], True))
    started = time.monotonic()
    stalled = raised(lambda: run_in("stalled", child("stalls", "time.sleep(600)"), seconds=2))
    took = time.monotonic() - started
    ctx.check("a fetch still running at the card's deadline is stopped there: its child is killed and its folder "
              "removed", getattr(stalled, "rule", None) == "deadline" and took < 2 + 20 and staged() == before)
    with ThreadingHTTPServer(("127.0.0.1", 0), Stalling) as server:
        server.trickled = 0
        threading.Thread(target=server.serve_forever, daemon=True).start()
        redirect = child("redirect", f"sys.path.insert(0, {str(root / 'ci')!r})\nimport released_host as rh\n"
                                     "rh.allowed = lambda address: True\n"
                                     f"rh.download('http://127.0.0.1:{server.server_port}/asset', out / 'asset.zip', "
                                     "10, '0' * 64, time.monotonic() + 600)")
        started = time.monotonic()
        stopped = raised(lambda: run_in("redirect", redirect, seconds=4))
        took = time.monotonic() - started
        server.shutdown()
    ctx.check("a release download whose redirect stalls, its body coming a byte at a time inside every read's timeout, "
              "is stopped at the card's deadline", getattr(stopped, "rule", None) == "deadline" and took < 4 + 20
              and server.trickled > 0 and staged() == before)

    def refusing(path, *args, **kwargs):
        raise PermissionError(13, "fixture: not removable", str(path))

    kept_clean = raised(lambda: run_in("kept clean", fetches, rmtree=refusing))
    kept_failed = raised(lambda: run_in("kept failed", fetches, LookupError("the case failed"), rmtree=refusing))
    left = [held.get("kept clean"), held.get("kept failed")]
    for path in left:
        if path is not None and path.exists():
            shutil.rmtree(path)
    ctx.check("a fetched folder that cannot be removed is reported by name, and fails a run that had not failed "
              "already", getattr(kept_clean, "rule", None) == "cleanup" and isinstance(kept_failed, LookupError)
              and len(reports) == 2 and all(path is not None and path.name in report
                                            for path, report in zip(left, reports)))
    saved = os.environ.pop("TMPDIR")
    try:
        unset = raised(rh.staging)
    finally:
        os.environ["TMPDIR"] = saved
    ctx.equal("with no controlled TMPDIR the released bytes are not fetched at all",
              getattr(unset, "rule", None), "tmpdir")

    def interrupted(root, folder, deadline, here=rh.HERE, loader=None):
        (folder / "partial.zip").write_bytes(b"part")
        raise KeyboardInterrupt

    out, printed = ctx.working / "standalone", io.StringIO()
    with patched(rh, acquire=interrupted), contextlib.redirect_stderr(printed):
        first = raised(lambda: rh.main(["acquire", "--out", str(out)]))
    gone = not out.exists()
    with patched(rh, acquire=interrupted, rmtree=refusing), contextlib.redirect_stderr(printed):
        second = raised(lambda: rh.main(["acquire", "--out", str(out)]))
    stayed = out.exists()
    shutil.rmtree(out)
    ctx.check("standalone acquire --out removes what an interrupted fetch left, and reports a folder it cannot remove",
              isinstance(first, KeyboardInterrupt) and gone and isinstance(second, KeyboardInterrupt) and stayed
              and out.name in printed.getvalue())

    emulated = {"host": "linux-x86_64", "emulator": "qemu-aarch64"}
    guest = ctx.working / "guest"
    (guest / "bin").mkdir(parents=True)
    (guest / "empty").mkdir()
    curl = guest / "bin" / ("curl.exe" if os.name == "nt" else "curl")
    curl.write_bytes(b"")
    curl.chmod(0o755)

    def loader(version):
        script = guest / f"ld-{version}.py"
        script.write_text(f"print('ld.so (GNU libc) stable release version {version}.')\n", encoding="utf-8")
        return [sys.executable, str(script)]

    def checked(path, command):
        saved = os.environ["PATH"]
        os.environ["PATH"] = str(path)
        try:
            return rh.preflight(root, "linux", emulated, command)
        except sc.Refused as error:
            return str(error)
        finally:
            os.environ["PATH"] = saved

    absent = [str(guest / "ld-linux-aarch64.so.1")]
    found = {"no guest loader": checked(guest / "bin", absent),
             "a guest with glibc 2.35": checked(guest / "bin", loader("2.35")),
             "no curl": checked(guest / "empty", loader("2.39")),
             "a guest with glibc 2.39 and curl": checked(guest / "bin", loader("2.39"))}
    ctx.check("before any download on Linux the arm64 guest the released Host runs in is checked, and each missing "
              "piece refused by name: the guest loader, glibc 2.39, curl",
              found["no guest loader"].startswith("runtime:") and absent[0] in found["no guest loader"]
              and found["a guest with glibc 2.35"].startswith("runtime:") and "2.39" in found["a guest with glibc 2.35"]
              and "2.35" in found["a guest with glibc 2.35"]
              and found["no curl"].startswith("runtime:") and "curl" in found["no curl"]
              and found["a guest with glibc 2.39 and curl"] == "2.39")
    calls.clear()
    with patched(rh, runner=lambda here: emulated, urlopen=serving(Served([body], landed))):
        ordered = raised(lambda: rh.acquire(root, ctx.working / "fetching", time.monotonic() + 60, "linux", absent))
    ctx.check("acquire() runs that check before it reads a record or downloads a byte",
              getattr(ordered, "rule", None) == "runtime" and calls == [])

    programs = [guest / "yuki-core", guest / "yuki-web-fetch"]
    for program in programs:
        program.write_bytes(b"")

    def listing(missing):
        """A guest loader that reports glibc 2.39 and, asked to --list an executable named missing, a library it
        cannot find."""
        script = guest / f"ld-list-{missing}.py"
        script.write_text("import sys\nif sys.argv[1] == '--version':\n"
                          "    print('ld.so (GNU libc) stable release version 2.39.')\n"
                          f"elif sys.argv[2].endswith({missing!r}):\n    print('\\tlibfixture.so.1 => not found')\n"
                          "else:\n    print('\\tlibc.so.6 => /lib/aarch64-linux-gnu/libc.so.6')\n", encoding="utf-8")
        return [sys.executable, str(script)]

    linked = {"every library found": raised(lambda: rh.linked(root, emulated, programs, listing("absent-program"))),
              "web-fetch lacking one": raised(lambda: rh.linked(root, emulated, programs, listing("yuki-web-fetch")))}
    ctx.check("once the Host and plugins are unpacked, the arm64 guest's loader resolves every executable's libraries "
              "before any of them starts, and one lacking a library is refused by its file's name",
              linked["every library found"] is None and getattr(linked["web-fetch lacking one"], "rule", None) == "runtime"
              and "yuki-web-fetch" in str(linked["web-fetch lacking one"]))


def prove_admission(ctx, root):
    """cells.admit() on zips made here: a released plugin is unpacked only from a zip whose plugin.toml is the
    pinned one and whose program is a regular file at its top level."""
    pinned = (root / COMPAT / "extensions/releases/web-fetch/0.1.0/plugin.toml").read_bytes()
    program = tomllib.loads(pinned.decode("utf-8"))["program"] + cells.EXECUTABLE

    def made(members):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as bundle:
            for name, mode, content in members:
                info = zipfile.ZipInfo(name)
                info.external_attr = mode << 16
                bundle.writestr(info, content)
        return data.getvalue()

    regular = (program, stat.S_IFREG | 0o755, b"#!/bin/sh\nexit 3\n")
    manifest = ("plugin.toml", stat.S_IFREG | 0o644, pinned)
    widened = pinned.replace(b'grants = ["tool.call"]', b'grants = ["tool.call", "code.execute"]')
    zips = {"conforming": [manifest, regular],
            "with another plugin.toml": [("plugin.toml", stat.S_IFREG | 0o644, widened), regular],
            "with no plugin.toml": [regular],
            "without its program": [manifest],
            "whose program is a directory": [manifest, (program, stat.S_IFDIR | 0o755, b"")],
            "whose program is a link": [manifest, (program, stat.S_IFLNK | 0o777, b"/bin/sh")],
            "with a member outside its top level": [manifest, regular, ("../escape", stat.S_IFREG | 0o644, b"x")]}
    outcomes = {}
    for number, (label, members) in enumerate(zips.items()):
        folder = ctx.working / f"admit-{number}"
        folder.mkdir()
        try:
            admitted, binary = cells.admit(made(members), pinned, folder)
            outcomes[label] = (admitted == tomllib.loads(pinned.decode("utf-8")) and binary.is_file()
                               and binary.read_bytes() == regular[2])
        except ValueError:
            outcomes[label] = sorted(path.name for path in folder.iterdir())
    ctx.equal("a released plugin's zip is admitted only when its plugin.toml is the pinned one, byte for byte, and its "
              "program a regular file at its top level; any other is refused before a byte of it is unpacked",
              outcomes, {"conforming": True, **{label: [] for label in zips if label != "conforming"}})


def prove_relay(ctx):
    """relay.py, as the web-fetch cell starts it, under each proxy setting the released Host could hand it: the Host
    passes on only the variables plugin.toml names, and only those that are set, and the released plugin given no
    proxy, or an empty one, has curl connect straight to the document's public address."""
    expected = "http://127.0.0.1:9"
    program = ctx.working / "relay-child.py"
    program.write_text("import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('started')\n", encoding="utf-8")
    settings = {"the expected proxy and an empty NO_PROXY": {"YUKI_WEB_FETCH_HTTP_PROXY": expected,
                                                             "YUKI_WEB_FETCH_NO_PROXY": ""},
                "no proxy": {"YUKI_WEB_FETCH_NO_PROXY": ""},
                "an empty proxy": {"YUKI_WEB_FETCH_HTTP_PROXY": "", "YUKI_WEB_FETCH_NO_PROXY": ""},
                "another proxy": {"YUKI_WEB_FETCH_HTTP_PROXY": "http://127.0.0.1:10", "YUKI_WEB_FETCH_NO_PROXY": ""},
                "no NO_PROXY": {"YUKI_WEB_FETCH_HTTP_PROXY": expected},
                "a NO_PROXY naming the document's host": {"YUKI_WEB_FETCH_HTTP_PROXY": expected,
                                                          "YUKI_WEB_FETCH_NO_PROXY": "93.184.216.34"}}
    base = {key: value for key, value in os.environ.items() if not key.startswith("YUKI_WEB_FETCH_")}
    outcomes = {}
    for number, (label, setting) in enumerate(settings.items()):
        started, log = ctx.working / f"relay-{number}.started", ctx.working / f"relay-{number}.jsonl"
        done = subprocess.run([sys.executable, str(cells.RELAY), "--web-fetch-proxy", expected, sys.executable, str(log),
                               str(ctx.working), "none", str(program), str(started)], cwd=ctx.working,
                              env=dict(base, **setting), stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        outcomes[label] = (started.exists(), done.returncode == 0)
    ctx.equal("the relay starts web-fetch only when the Host hands it the loopback proxy the fixture expects and an "
              "empty NO_PROXY: with the proxy missing, empty or another, or NO_PROXY missing or set, it exits before "
              "the plugin starts", outcomes,
              {label: (number == 0, number == 0) for number, label in enumerate(settings)})


def prove_lock_wait(ctx):
    """cells.unlocked(), what the memory-maintenance cell waits on before its cold restart, against a lock held here
    and a lock call that fails."""
    path = ctx.working / "worker.lock"
    path.write_bytes(b"")
    if os.name == "nt":
        import msvcrt
        module, name = msvcrt, "locking"

        def hold(handle, release=False):
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if release else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        module, name = fcntl, "flock"

        def hold(handle, release=False):
            fcntl.flock(handle, fcntl.LOCK_UN if release else fcntl.LOCK_EX | fcntl.LOCK_NB)
    free = cells.unlocked(path)
    with path.open("r+b") as other:
        hold(other)
        try:
            contended = cells.unlocked(path)
        finally:
            hold(other, release=True)

    def failing(*args):
        raise OSError(errno.EIO, "fixture: the lock call failed")

    with patched(module, **{name: failing}):
        failed = raised(lambda: cells.unlocked(path))
    ctx.check("the wait for the maintenance worker's job lock retries only while another holder has it: a free lock "
              "is taken and let go, a held one waited on, and any other failure surfaces with its cause",
              free is True and contended is False and isinstance(failed, OSError) and failed.errno == errno.EIO)


def capability_steps(initialized):
    """What an SDK does with what only a declaration changes: the candidate's method on a connection whose 1.4
    Host never declared it, then on one whose Host does; a Host call to a stable method, the same frame before
    and after the Host declares it; and an inbound event carrying the candidate's field, which a 1.4 Host
    declares without the field."""
    candidate = copy.deepcopy(initialized)
    candidate["method_revisions"] += [{"name": "forget.ack", "revision": 1}, {"name": "tool.call", "revision": 1}]
    gateway = copy.deepcopy(initialized)
    gateway["method_revisions"].append({"name": "gateway.inbound", "revision": 1})
    ack = {"key": "fixture-key", "watermark": 1, "proof": "fixture-proof"}
    source = {"event": 1, "include_origin": True, "mention_cursor": 0}
    call = {"jsonrpc": "2.0", "id": "host-1", "method": "tool.call", "params": TOOL}
    return [
        {"op": "negotiate", "initialized": initialized},
        {"op": "request", "id": 9001, "method": "forget.ack", "params": ack},
        {"op": "receive", "frame": call},
        {"op": "request", "id": 9002, "method": "participation.source", "params": source},
        {"op": "negotiate", "initialized": candidate},
        {"op": "request", "id": 9003, "method": "forget.ack", "params": ack},
        {"op": "request", "id": 9004, "method": "participation.source", "params": source},
        {"op": "receive", "frame": call},
        {"op": "negotiate", "initialized": gateway},
        {"op": "request", "id": 9005, "method": "gateway.inbound", "params": dict(INBOUND, sender_profile={"nickname": "n"})},
    ]


def run(ctx):
    root = ctx.root
    api = json.loads((ctx.output / "api10-sdk-consumers.json").read_bytes())
    ctx.equal("the original Python entry points keep their separate API contract",
              [api["api_version"], api["exports"], api["module_values"]], ["10.0", [6, 21], 13])
    ctx.check("the original SDK consumer tests ran without a failure or skip",
              bool(api["tests"]) and api["failure_count"] == api["skipped_count"] == 0)
    ctx.check("ci/stable_contract.py, the 1.4 lock's builder and checker, is in the checkout",
              (root / "ci/stable_contract.py").is_file())
    sc = load(root)
    ctx.equal("the checkout agrees with the released records: its lock, its generated SDKs, the released plugins' "
              "grants and its IDL", sc.check(root), [])

    # -- the released 1.4, never the preview --------------------------------------------------------------------
    lock = sc.build_lock(root)
    ctx.equal("the committed lock is the one the released records give", read(root / sc.LOCK), lock)
    index = read(root / COMPAT / "releases.json")
    receipt = read(root / COMPAT / "plugin-base-v1.4.0/release-receipt.json")
    stable = lock["stable"]
    ctx.equal("the lock's stable set is the 1.4.0 receipt's methods without initialize, 23 of them",
              (sorted(stable["methods"]), len(stable["methods"])),
              (sorted(set(receipt["methods"]) - {"initialize"}), 23))
    release = index["core"]["releases"]["plugin-base-v1.4.0"]
    ctx.equal("the lock's 1.4 is the commit, manifest and surface the plugin-base-v1.4.0 tag published",
              (stable["source_commit"], stable["manifest_sha256"], stable["surface_sha256"]),
              (release["commit"], release["assets"]["manifest.json"]["sha256"], receipt["surface_sha256"]))
    ctx.equal("the chain runs from the 1.0 base to 1.4, each minor's parent the digest of the one before",
              [(link["version"], link["parent_stable_digest"]) for link in lock["chain"]],
              [(link["version"], previous and previous["stable_digest"])
               for previous, link in zip([None, *lock["chain"]], lock["chain"])])
    ctx.equal("the chain's tags are the five published stable releases, none a prerelease",
              [link["tag"] for link in lock["chain"]],
              sorted(n for n, r in index["core"]["releases"].items()
                     if n.startswith("plugin-base-v") and not r["prerelease"] and not r["draft"]))
    declared_steps = []
    for step in lock["increments"]:
        manifest = read(root / COMPAT / f"plugin-base-v{step['to']}/manifest.json")
        news = sorted(n for n, c in manifest["selection"].items() if c == {"new_method": True})
        fields = sorted([n, p] for n, c in manifest["selection"].items() for p in c.get("fields", []))
        declared_steps.append(([m["name"] for m in step["methods"]], sorted([f["method"], f["path"]] for f in step["fields"]))
                              == (news, fields))
    ctx.check("each minor's method, field and grant increment is exactly the selection its manifest declares",
              len(declared_steps) == 4 and all(declared_steps))
    ctx.check("each increment row names the method's direction, grant, revision and schema digests",
              all({"direction", "grant", "revision", "params_sha256", "result_sha256"} <= row.keys()
                  for step in lock["increments"] for row in step["methods"]))
    development = sc.development(root)
    ctx.equal("the lock's stable SDK packages are the released 1.4.0 crate and wheel",
              {k: stable["packages"][k] for k in ("rust-sdk", "python-sdk")},
              {"rust-sdk": {"name": "yuki-plugin-sdk-1.4.0.crate", "version": "1.4.0",
                            "sha256": read(root / COMPAT / "plugin-base-v1.4.0/manifest.json")["assets"]["rust-sdk"]["sha256"]},
               "python-sdk": {"name": "yuki_plugin_sdk-1.4.0-py3-none-any.whl", "version": "1.4.0",
                              "sha256": read(root / COMPAT / "plugin-base-v1.4.0/manifest.json")["assets"]["python-sdk"]["sha256"]}})
    for kind in ("rust", "python"):
        ctx.rejects(f"main's development {kind} SDK version is refused as the stable package", sc.Refused,
                    lambda kind=kind: sc.stable_version(development[kind], kind))
    preview = read(root / "protocol/plugin/method-index.json")
    ctx.equal("the root method index is the initialize-only handshake preview",
              (sorted(preview["methods"]), preview["status"].startswith("unpublished-")), (["initialize"], True))
    kit = sc.support(root)
    for name, document in (("protocol/plugin/method-index.json", preview),
                           ("the audit's protocol-method-index.json", read(root / sc.PREVIEWS[1])),
                           ("the 1.4 support kit's sdk/method-index.json", json.loads(kit["sdk/method-index.json"])),
                           ("the 1.4 support kit's host schema", json.loads(kit["sdk/host-schema.json"]))):
        ctx.rejects(f"{name} is refused as the 1.4 stable set", sc.Refused, lambda d=document, n=name: sc.stable_set(d, n))

    planter = Planter(ctx)
    planted = planter.copy()
    forge(planted, "plugin-base-v1.4.0", "manifest.json", (root / "protocol/plugin/method-index.json").read_bytes())
    ctx.equal("the root method index forged in as the 1.4 manifest, every digest rewritten, turns the check red as "
              "a preview", rules(forger_signs(ctx, sc, planted, "plugin-base-v1.4.0")), {"preview-index"})
    planted = planter.copy()
    shutil.copyfile(root / "protocol/plugin/method-index.json", planted / COMPAT / "plugin-base-v1.4.0/manifest.json")
    ctx.equal("the root method index copied over the 1.4 manifest turns the check red on its bytes",
              rules(sc.check(planted)), {"release-bytes"})
    planted = planter.copy()
    edit_json(planted / sc.LOCK, lambda value: value["stable"].update(methods={}))
    ctx.equal("a committed lock edited to the preview's empty business set turns the check red",
              rules(sc.check(planted)), {"lock"})
    planted = planter.copy()
    alpha = read(planted / COMPAT / "plugin-base-v1.4.0/release-receipt.json")
    alpha["sdk_versions"] = development
    forge(planted, "plugin-base-v1.4.0", "release-receipt.json", dump(alpha))
    ctx.equal("a 1.4 receipt forged to name main's development SDKs is refused as the stable package",
              rules(forger_signs(ctx, sc, planted, "plugin-base-v1.4.0")), {"development-sdk"})
    planted = planter.copy()
    edit_json(planted / COMPAT / "plugin-base-v1.2.0/manifest.json", lambda v: v.update(parent_stable_digest="0" * 64))
    forge(planted, "plugin-base-v1.2.0", "manifest.json",
          (planted / COMPAT / "plugin-base-v1.2.0/manifest.json").read_bytes())
    ctx.equal("a minor forged to extend another parent breaks the chain",
              rules(forger_signs(ctx, sc, planted, "plugin-base-v1.2.0")), {"chain"})
    for label, change in (("drop a 1.3 method", lambda methods: methods.pop("participation.feedback")),
                          ("change a 1.3 method's grant",
                           lambda methods: methods["participation.feedback"].update(grant="participation.promote"))):
        planted = planter.copy()
        one = read(planted / COMPAT / "plugin-base-v1.4.0/manifest.json")
        change(one["surface"]["methods"])
        # A thorough forger: the surface digest and the method list rewritten wherever 1.4's records name them.
        one["surface_sha256"] = hashlib.sha256(sc.encoded(one["surface"])).hexdigest()
        receipt = read(planted / COMPAT / "plugin-base-v1.4.0/release-receipt.json")
        receipt.update(surface_sha256=one["surface_sha256"], methods=sorted(["initialize", *one["surface"]["methods"]]))
        forge(planted, "plugin-base-v1.4.0", "release-receipt.json", dump(receipt))
        forge(planted, "plugin-base-v1.4.0", "manifest.json", dump(one))
        problems = forger_signs(ctx, sc, planted, "plugin-base-v1.4.0")
        ctx.check(f"a 1.4 manifest forged to {label}, its digests rewritten, is refused as no additive minor",
                  rules(problems) == {"chain"} and "is not additive" in problems[0][1])

    # -- old releases stay as published -------------------------------------------------------------------------
    planted = planter.copy()
    originals = sorted(p for p in (planted / COMPAT).rglob("*") if p.is_file()
                       and p.name not in ("releases.json", "stable-1.4-contract-lock.json", "capability-handoff-schema.json"))
    refused = []
    for path in originals:
        kept = path.read_bytes()
        path.write_bytes(kept[:-1] + bytes([kept[-1] ^ 1]))
        refused.append(rules(sc.check(planted)) == {"release-bytes"})
        path.write_bytes(kept)
    ctx.equal("a changed byte in any released record, core or extension, is refused on its bytes",
              (len(refused), all(refused)),
              (len(index["extensions"]["files"]) + sum(map(len, sc.DOWNLOADS.values())), True))

    # -- each release as its signer signed it ---------------------------------------------------------------------
    pinned = read(root / "docs/taskbook/v4.1/DELIVERY-MANIFEST.json")["pinned_sources"]["extensions"]["commit"]
    ctx.equal("the extension files are read at the extensions commit the taskbook pins",
              (index["extensions"]["pin"], sc.EXTENSIONS_PIN), (pinned, pinned))
    planted = planter.copy()
    edit_json(planted / COMPAT / "releases.json", lambda v: v["extensions"].update(pin="0" * 40))
    ctx.equal("an extensions pin of forty zeros is refused", rules(sc.check(planted)), {"pin"})
    planted = planter.copy()
    main = "yuki-plugin-base-1.4.0.zip"
    sums = planted / COMPAT / "plugin-base-v1.4.0/SHA256SUMS"
    real = index["core"]["releases"]["plugin-base-v1.4.0"]["assets"][main]["sha256"]
    sums.write_bytes(sums.read_bytes().replace(real.encode(), b"0" * 64))
    edit_json(planted / COMPAT / "releases.json", lambda v: v["core"]["releases"]["plugin-base-v1.4.0"]["assets"].update({
        main: {"size": 1, "sha256": "0" * 64}, "SHA256SUMS": {"size": sums.stat().st_size, "sha256": sha(sums.read_bytes())}}))
    ctx.equal("a 1.4 main package digest zeroed in the index and in SHA256SUMS is refused on the release's signature",
              rules(sc.check(planted)), {"signature"})
    planted = planter.copy()
    key = other_key(ctx)
    forge(planted, "plugin-base-v1.4.0", "signer.pub", (key.with_suffix(".pub")).read_bytes())
    resign(planted, "plugin-base-v1.4.0", key)
    ctx.equal("a release signed again by another key, its signer.pub and every digest rewritten, is refused: the key is "
              "not the one pinned for it", rules(sc.check(planted)), {"signer"})
    planted = planter.copy()
    forged_receipt = read(planted / COMPAT / "plugin-base-v1.4.0/release-receipt.json")
    forged_receipt["assets"][main] = "0" * 64
    forge(planted, "plugin-base-v1.4.0", "release-receipt.json", dump(forged_receipt))
    problems = forger_signs(ctx, sc, planted, "plugin-base-v1.4.0")
    ctx.equal("a 1.4 receipt naming another main package than its signed SHA256SUMS is refused, even under a trusted key",
              rules(problems), {"receipt"})
    planted = planter.copy()
    path = "compat/stable-1.4/source.lock.json"
    source_lock = read(planted / COMPAT / "extensions" / path)
    source_lock["asset_sha256"][main] = "0" * 64
    forge_extension(planted, path, dump(source_lock))
    ctx.equal("the extensions' 1.4 source lock forged to name another main package, its blob rewritten, is refused",
              rules(sc.check(planted)), {"source-lock"})
    planted = planter.copy()
    listed = (planted / COMPAT / "releases.json").read_bytes()
    dropped = {}
    for path in sorted(index["extensions"]["files"]):
        edit_json(planted / COMPAT / "releases.json", lambda value, path=path: value["extensions"]["files"].pop(path))
        dropped[path] = rules(sc.check(planted))
        (planted / COMPAT / "releases.json").write_bytes(listed)
    ctx.equal("any extensions file the records rest on, a run's receipt among them, left out of the release index is "
              "refused, though the check could still read it",
              (len(dropped), "artifacts/EXT-026/01/self-tick-diff.json" in dropped, set(map(frozenset, dropped.values()))),
              (12, True, {frozenset({"extensions-index"})}))
    signed = {link["version"]: link for link in lock["chain"]}
    ctx.equal("each release's SHA256SUMS is signed by the key pinned for that release, and the lock names it",
              {v: (link["signer_sha256"], link["sha256sums"]) for v, link in signed.items()},
              {v: (sc.SIGNERS[v], index["core"]["releases"][f"plugin-base-v{v}"]["assets"]["SHA256SUMS"]["sha256"])
               for v in sc.STABLE})
    ctx.equal("each signed SHA256SUMS lists every asset GitHub serves for its release but itself and its signature",
              {v: link["signed"] for v, link in signed.items()},
              {v: {n: e["sha256"] for n, e in index["core"]["releases"][f"plugin-base-v{v}"]["assets"].items()
                   if n not in ("SHA256SUMS", "SHA256SUMS.sig")} for v in sc.STABLE})
    ctx.equal("the 1.4 main package digest the lock holds is the one its release signed",
              stable["packages"]["yuki-plugin-base-1.4.0.zip"]["sha256"], signed["1.4.0"]["signed"]["yuki-plugin-base-1.4.0.zip"])
    # Every input but the Markdown beside the IDL, which the contract never reads.
    if (root / ".yuki-source.json").is_file():
        # The hjw runner's copy: no .git, and each file checked against the sending checkout's digests on arrival.
        tracked, differing = snapshot_differences(root, read(root / ".yuki-source.json")["files"])
    else:
        tracked = [p for p in subprocess.run(["git", "ls-files", "-z", "--", *INPUTS], cwd=root, check=True,
                                             capture_output=True, timeout=60).stdout.decode().split("\0")[:-1]
                   if not p.endswith(".md")]
        windows, committed = checkout_bytes(root, tracked, "true"), checkout_bytes(root, tracked, "false")
        differing = sorted(p for p in tracked if windows[p] != committed[p])
    ctx.equal("every file the contract reads holds its committed bytes: unchanged by a Windows checkout "
              "(core.autocrlf=true) where Git is, and the sending checkout's snapshot bytes where it is not",
              (len(tracked) > 50, differing), (True, []))

    # -- both SDKs from one IDL -------------------------------------------------------------------------------
    rows = sc.generated_diff(root)
    ctx.check("every file protocol/plugin/generate.py makes is the checkout's copy, Rust and Python alike",
              rows and all(row["equal"] for row in rows) and {row["sdk"] for row in rows} >= {"rust", "python"})
    projections = {row["sdk"]: row["generated_sha256"] for row in rows if row["path"].endswith("host-preview.json")}
    ctx.check("the Rust and Python SDKs carry one host projection, byte for byte",
              set(projections) == {"rust", "python"} and len(set(projections.values())) == 1)
    idl = sorted(sc.canonical(root)[1])
    mutations = []
    for relative in idl:
        planted = planter.copy()

        def plant(value, relative=relative):
            if relative.endswith("handshake.schema.json"):
                value["$defs"]["Declaration"]["properties"]["name"]["maxLength"] -= 1
            else:
                first = sorted(value["methods"])[0]
                value["methods"][first]["params"].setdefault("properties", {})["planted_field"] = {"type": "string"}
        edit_json(planted / relative, plant)
        stale = [row["path"] for row in sc.generated_diff(planted) if not row["equal"]]
        mutations.append({"file": relative, "stale": stale, "rules": sorted(rules(sc.check(planted)))})
    ctx.check("changing any one IDL file without regenerating turns the check red, naming a stale Rust and a stale "
              "Python file", len(mutations) == len(idl) >= 3 and all("sdk-stale" in m["rules"]
                                                         and any(p.startswith("sdk/rust/") for p in m["stale"])
                                                         and any(p.startswith("sdk/python/") for p in m["stale"])
                                                         for m in mutations))
    planted = planter.copy()
    with (planted / "sdk/rust/src/generated.rs").open("a", encoding="utf-8") as generated:
        generated.write("// hand edit\n")
    ctx.equal("an SDK file edited without its IDL is stale too",
              [row["path"] for row in sc.generated_diff(planted) if not row["equal"]], ["sdk/rust/src/generated.rs"])
    planted = planter.copy()
    edit_json(planted / "protocol/plugin/participation/methods.json",
              lambda v: v["methods"]["participation.source"]["params"]["properties"].update(planted_field={"type": "string"}))
    for path, data in sc.generator(planted).generate(planted).items():
        if "sdk/rust/" in path.as_posix():
            path.write_bytes(data)
    ctx.equal("regenerating only the Rust SDK after an IDL change leaves the Python SDK stale, and the check names it",
              sorted(row["path"] for row in sc.generated_diff(planted) if not row["equal"] and row["sdk"]),
              ["sdk/python/yuki_plugin_sdk/host-preview.json"])
    planted = planter.copy()
    group = planted / "protocol/plugin/fixture-group/methods.json"
    group.parent.mkdir()
    group.write_bytes(dump({"methods": {"fixture.extra": sc.canonical(root)[0]["methods"]["forget.ack"]}}))
    ctx.equal("a new IDL group directory leaves both SDK projections stale until they are regenerated",
              sorted(row["path"] for row in sc.generated_diff(planted) if not row["equal"] and row["sdk"]),
              ["sdk/python/yuki_plugin_sdk/host-preview.json", "sdk/rust/src/host-preview.json"])
    regenerate(sc, planted)
    ctx.check("regenerated, both SDK projections carry the new group's method, and the IDL and the SDKs agree",
              all("fixture.extra" in read(planted / p)["methods"] for p in ("sdk/rust/src/host-preview.json",
                                                                           "sdk/python/yuki_plugin_sdk/host-preview.json"))
              and "fixture.extra" in sc.canonical(planted)[0]["methods"] and sc.check(planted) == [])
    for label, relative, change in (
            ("another wire", "gateway/host-preview.json", lambda v: v.update(wire="stdio-jsonrpc-fixture")),
            ("another host schema revision", "gateway/host-preview.json", lambda v: v.update(schema_revision=3)),
            ("the released initialize feature removed", "handshake.schema.json", lambda v: v["x-yuki"].update(features=[])),
            ("another initialize schema", "handshake.schema.json",
             lambda v: v["$defs"]["Initialized"]["required"].remove("grants"))):
        planted = planter.copy()
        edit_json(planted / "protocol/plugin" / relative, change)
        regenerate(sc, planted)
        problems = rules(sc.check(planted))
        ctx.check(f"{label} in the IDL, both SDKs regenerated, is breaking, and the check says it needs a major",
                  "breaking" in problems and "sdk-stale" not in problems)
    planted = planter.copy()
    edit_json(planted / "protocol/plugin/handshake.schema.json", lambda v: v["x-yuki"]["features"].append("fixture.feature"))
    regenerate(sc, planted)
    ctx.equal("a feature added to the initialize contract, both SDKs regenerated, is additive: the check passes",
              sc.check(planted), [])
    featured = Path(shutil.copytree(planted, ctx.working / "featured-root"))  # the planter replaces its copies

    # -- what a retirement or a candidate may do to 1.4 ---------------------------------------------------------
    links = sc.chain(root, sc.records(root))
    released = links[-1]["manifest"]["surface"]
    stable_contract, current = sc.released_contract(root), sc.checkout_contract(root)
    verdict = sc.classify(stable_contract, current)
    ctx.equal("the checkout's IDL keeps every 1.4 method, extending some only by optional fields",
              (verdict["breaking"], sorted(verdict["kept"] + verdict["extended"])), ([], sorted(released["methods"])))
    ctx.equal("the checkout keeps 1.4's wire, schema revisions and initialize contract, adding no feature",
              (verdict["breaking"], verdict["features"], current["handshake"] == stable_contract["handshake"]), ([], [], True))
    for label, change in (
            ("removing a stable method", lambda v: v["methods"].pop("participation.feedback")),
            ("changing a stable method's grant", lambda v: v["methods"]["participation.feedback"].update(grant="llm.complete")),
            ("making a stable field required", lambda v: v["methods"]["participation.feedback"]["params"]["required"].append("allow_missing_proposal")),
            ("changing a stable field's type", lambda v: v["methods"]["participation.feedback"]["params"]["properties"].update(allow_missing_proposal={"type": "string"}))):
        planted = planter.copy()
        edit_json(planted / "protocol/plugin/participation/methods.json", change)
        ctx.check(f"{label} in the IDL is breaking, and the check says it needs a major",
                  "breaking" in rules(sc.check(planted))
                  and sc.classify(stable_contract, sc.checkout_contract(planted))["verdict"] == "breaking-major")
    spare = next(n for n in verdict["candidate_only"] if n.startswith("code.")) if any(
        n.startswith("code.") for n in verdict["candidate_only"]) else verdict["candidate_only"][0]
    dropped = copy.deepcopy(current)
    dropped["surface"]["methods"].pop(spare)
    ctx.equal("a method no release made stable, a Code one where any is left, drops from the candidate without "
              "breaking 1.4", sc.classify(stable_contract, dropped)["breaking"], [])
    retired = sc.classify(stable_contract, current, retired={"tool.call", spare})
    ctx.equal("retiring a stable method to a permanent refusal is breaking; retiring a candidate-only one is not",
              ([(b["part"], b["name"]) for b in retired["breaking"]], retired["retired_candidate_only"]),
              ([("method", "tool.call")], [spare]))

    # -- released plugins on the released 1.4 ----------------------------------------------------------------------
    plugins = lock["consumers"]["released_plugins"]
    ctx.equal("every released extension plugin is in the lock, declaring only grants 1.4 has",
              (sorted(p["tag"] for p in plugins), [p["tag"] for p in plugins if p["outside_stable"]]),
              (sorted(n for n, r in index["extensions"]["releases"].items() if n.startswith("plugin/") and not r["draft"]
                      and not r["prerelease"]), []))
    surfaces = {link["version"]: link["manifest"]["surface"]["methods"] for link in links}
    unchanged = []
    for plugin in plugins:
        at = surfaces[plugin["stable_at_publication"]]
        for name, spec in at.items():
            if spec["grant"] in plugin["grants"]:
                try:
                    sc.additive(spec, released["methods"][name])
                    unchanged.append(True)
                except (ValueError, KeyError):
                    unchanged.append(False)
    ctx.check("each method a released plugin could call when it was published is in 1.4, unchanged or only extended",
              unchanged and all(unchanged))
    statuses = {p["tag"]: {platform: entry["status"] for platform, entry in p["on_latest"].items()} for p in plugins}
    feishu = index["extensions"]["releases"]["plugin/feishu/v0.1.0"]["assets"]
    matrix = read(root / COMPAT / "plugin-base-v1.4.0/manifest.json")["compatibility_matrix"]
    ctx.equal("feishu 0.1.0's released bytes are the ones the 1.4 qualification ran on all three platforms",
              sorted(e["sha256"] for n, e in feishu.items() if n.endswith(".zip")),
              sorted(matrix[p]["feishu"]["consumer_sha256"] for p in ("linux", "macos", "windows")))
    ctx.equal("the lock calls feishu 0.1.0 qualified and participation 0.1.0 replayed on the released 1.4, per platform",
              (statuses["plugin/feishu/v0.1.0"], statuses["plugin/participation/v0.1.0"]),
              ({p: "qualified" for p in ("linux", "macos", "windows")}, {p: "replayed" for p in ("linux", "macos", "windows")}))
    ctx.equal("participation 0.2.0's released bytes passed on the released 1.4 Host on every platform, by EXT-026's "
              "receipt at the pin", statuses["plugin/participation/v0.2.0"], {p: "receipt" for p in PLATFORMS})
    released_bytes = {p["tag"]: {e["sha256"] for e in index["extensions"]["releases"][p["tag"]]["assets"].values()}
                      for p in plugins}
    ctx.check("each cell a record ran names the locked 1.4 Host of its platform and the plugin's released bytes",
              all(e["host_sha256"] == stable["packages"]["host-" + platform]["sha256"]
                  and e["package_sha256"] in released_bytes[p["tag"]]
                  for p in plugins for platform, e in p["on_latest"].items() if e["status"] in RUN))
    ctx.check("a released plugin whose bytes no 1.4 record ran stays pending with its reason, never verified",
              all(e["status"] in RUN or (e["status"] == "pending" and e["reason"])
                  for p in plugins for e in p["on_latest"].values()))
    receipt_path = "artifacts/EXT-026/01/self-tick-diff.json"
    for label, field, value in (("another Host than the locked one", "host_binary_sha256",
                                 stable["packages"]["host-linux"]["sha256"]),
                                ("other bytes than the released package", "package_sha256", "0" * 64)):
        planted = planter.copy()
        edit_json(planted / COMPAT / "extensions" / receipt_path, lambda v: v["platforms"]["macos"].update({field: value}))
        forge_extension(planted, receipt_path, (planted / COMPAT / "extensions" / receipt_path).read_bytes())
        cell = next(p for p in sc.build_lock(planted)["consumers"]["released_plugins"]
                    if p["tag"] == "plugin/participation/v0.2.0")["on_latest"]["macos"]
        ctx.equal(f"a receipt naming {label} for its platform runs no cell: it stays pending", cell["status"], "pending")
    planted = planter.copy()
    toml = planted / COMPAT / "extensions/releases/web-fetch/0.1.0/plugin.toml"
    forge_extension(planted, "releases/web-fetch/0.1.0/plugin.toml",
                    toml.read_bytes().replace(b'grants = ["tool.call"]', b'grants = ["tool.call", "code.execute"]'))
    ctx.check("a released plugin needing a grant 1.4 lacks turns the check red",
              "released-plugin" in rules(sc.check(planted)))

    # -- participation 0.1.0's recorded conversations, through the released 1.4 SDKs ----------------------------
    wires = sc.wires(kit)
    handshake = json.loads(kit["sdk/handshake.schema.json"])
    frames = sum(len(rows) for rows in wires.values())
    ctx.equal("every frame of participation 0.1.0's six recorded wires on the released 1.4 Host conforms to the lock",
              (len(wires), frames > 0, {name: sc.frame_problems(rows, released["methods"], handshake)
                                        for name, rows in wires.items()}),
              (6, True, {name: [] for name in wires}))
    flipped = [dict(row, direction="from_host" if row["direction"] == "from_plugin" else "from_plugin")
               for row in wires["linux/rule-wire.jsonl"]]
    ctx.equal("the same wire with every direction reversed is refused, each call for the way it goes",
              {n for n, why in sc.frame_problems(flipped, released["methods"], handshake) if "direction" in why},
              {n for n, row in enumerate(flipped) if "method" in row["frame"]})
    sound = [{"direction": "from_plugin", "frame": CALL},
             {"direction": "from_host", "frame": {"jsonrpc": "2.0", "id": 7, "result": {"accepted": True, "event": 1}}}]
    broken = {"a call with no jsonrpc": (0, lambda frame: frame.pop("jsonrpc")),
              "a reply of another JSON-RPC version": (1, lambda frame: frame.update(jsonrpc="1.0")),
              "a reply with neither result nor error": (1, lambda frame: frame.pop("result")),
              "a reply with both": (1, lambda frame: frame.update(error={"code": -32003, "message": "denied"}))}
    flagged = {}
    for label, (number, change) in broken.items():
        planted_rows = copy.deepcopy(sound)
        change(planted_rows[number]["frame"])
        flagged[label] = number in {n for n, _ in sc.frame_problems(planted_rows, released["methods"], handshake)}
    ctx.equal("a frame outside the JSON-RPC 2.0 envelope is refused, though its method and params conform",
              (sc.frame_problems(sound, released["methods"], handshake), flagged), ([], {label: True for label in broken}))
    business = {name: {n for n, row in enumerate(rows) if row["frame"].get("method") not in (None, "initialize")}
                for name, rows in wires.items()}
    refused_calls = {name: {n for n, why in sc.frame_problems(rows, {}, handshake) if why.endswith("is not in the contract")}
                     for name, rows in wires.items()}
    ctx.check("the same wires checked against the preview index's set have every business call refused by name",
              all(business.values()) and refused_calls == business)
    work = ctx.working / "sdks"
    work.mkdir()
    reproduction = sc.reproduce(root, work)
    steps = [step for rows in wires.values() for step in sc.replay_steps(rows)]
    first = next(s["initialized"] for s in sc.replay_steps(wires["macos/review-wire.jsonl"]) if s["op"] == "negotiate")
    probe = capability_steps(first)
    tail = len(steps)
    # One build per SDK: the recorded steps, then the candidate capability's steps after them.
    released_rust, released_build, released_probe = rust_probe(ctx, reproduction["crate"], steps + probe, "released 1.4")
    sys.path.insert(0, str(root / "ci/v4"))
    runner = importlib.import_module("windows")
    cards = read(root / "ci/checks.json")["cards"]
    fetched = runner.prefetches(cards["CORE-074"])
    locks = fetched if isinstance(fetched, list) else []
    probed = registry_crates(root / "sdk/rust/Cargo.lock") | registry_crates(reproduction["crate"] / "Cargo.lock")
    ctx.equal("the hjw runner fetches, before this card runs, only the lock its probes build from, the Rust SDK's, "
              "and it holds every registry crate they build offline",
              (fetched, sorted(probed - set().union(*(registry_crates(root / lock) for lock in locks)))),
              (["sdk/rust/Cargo.lock"], []))
    ctx.equal("every other card's prefetch is what it was before this card: the root lock for a Rust card, none for "
              "any other", {card: runner.prefetches(spec) for card, spec in cards.items() if card != "CORE-074"},
              {card: ["Cargo.lock"] if spec.get("rust") else [] for card, spec in cards.items() if card != "CORE-074"})
    released_python = python_probe(ctx, reproduction["wheel"], steps + probe, "released 1.4")
    old_rust, old_python = released_rust[tail:], released_python[tail:]
    released_rust, released_python = released_rust[:tail], released_python[:tail]
    requests = [n for n, s in enumerate(steps) if s["op"] == "request"]
    for label, decisions in (("Rust", released_rust), ("Python", released_python)):
        ctx.check(f"the released 1.4 {label} SDK takes every step of participation 0.1.0's recorded conversations",
                  len(decisions) == len(steps) and all(d["ok"] for d in decisions))
        ctx.check(f"each call the released 1.4 {label} SDK makes is the frame the plugin sent",
                  requests and all(decisions[n].get("frame") == steps[n]["recorded"] for n in requests))
    ctx.check("the released Rust and Python SDKs decide every recorded step alike", same_decisions(released_rust, released_python))
    host_refusals = {name: sc.host_refusals(rows) for name, rows in wires.items()}
    ctx.equal("the recorded wires hold the released Host's own refusals, apart from the SDKs': 18 error replies, each "
              "answering a call of the plugin, while the SDKs refuse no recorded step",
              (Counter(r["method"] for found in host_refusals.values() for r in found),
               {r["error"]["code"] for found in host_refusals.values() for r in found},
               sum(not d["ok"] for d in released_rust + released_python)),
              ({"llm.complete": 3, "participation.feedback": 9, "participation.source": 6}, {-32003}, 0))

    # -- the round trip: 1.4 regenerated, a candidate over it, both SDKs ------------------------------------------
    generated_rows = [r for r in reproduction["rows"] if r["kind"] == "generated"]
    ctx.check("this checkout's generator reproduces the released 1.4 SDKs' generated sources byte for byte, Rust and Python",
              len(generated_rows) == 5 and all(r["equal"] for r in generated_rows))
    featured_rows = [r for r in sc.reproduce(featured, ctx.working / "featured-reproduction")["rows"]
                     if r["kind"] == "generated"]
    ctx.check("the released 1.4 SDKs are rebuilt from 1.4's own handshake and surface, the support package's: from a "
              "checkout whose initialize contract adds a feature, all 5 generated files are still the released bytes",
              len(featured_rows) == 5 and all(r["equal"] for r in featured_rows))
    record, surface, candidate_files = sc.handoff(root, work, SELECTION)
    ctx.equal("the candidate handoff conforms to capability-handoff-schema.json and extends the locked 1.4",
              sc.handoff_problems(record, root), [])
    ctx.equal("the candidate's increment is the selection and nothing more: one method, one field, no new grant or feature",
              ([m["name"] for m in record["increment"]["methods"]], record["increment"]["fields"],
               record["increment"]["grants"], record["increment"]["features"]),
              (["forget.ack"], [{"method": "gateway.inbound", "path": ["params", "properties", "sender_profile"]}], [], []))
    rust_projection = candidate_files["sdk/rust/src/host-preview.json"]
    python_projection = candidate_files["sdk/python/yuki_plugin_sdk/host-preview.json"]
    ctx.check("both SDKs generated for the candidate carry its one IDL, and reading either back gives its surface",
              rust_projection == python_projection and sha(rust_projection) == record["candidate"]["surface_sha256"]
              and json.loads(rust_projection) == surface)
    ctx.equal("the candidate's host projection differs from the regenerated 1.4 one by exactly the increment",
              sc.projection_diff(reproduction["generated"]["sdk/rust/src/host-preview.json"], rust_projection),
              {k: record["increment"][k] for k in ("methods", "fields", "grants")})
    ctx.equal("the candidate's Rust models are the 1.4 ones; only the projection carries the increment",
              candidate_files["sdk/rust/src/generated.rs"], reproduction["generated"]["sdk/rust/src/generated.rs"])
    ctx.check("the handoff stays a candidate: unpublished, its producer measurement and consumer witness pending, "
              "consumers pinned to 1.4, its version only the next minor's slot",
              record["status"] == "candidate" and record["published"] is False
              and all(e["status"] == "pending" for e in record["promotion"].values())
              and record["consumer_pin"] == {"pinned": "1.4.0", "moves_after": "qualified"}
              and record["candidate"]["next_version"] == "1.5.0" and record["classification"] == "additive-minor")
    for label, change, rule in (
            ("published", lambda r: r.update(published=True), "schema"),
            ("qualified with its evidence pending", lambda r: r.update(status="qualified"), "schema"),
            ("additive with a broken stable method",
             lambda r: r["breaking"].append({"part": "method", "name": "tool.call", "change": "removed"}), "schema"),
            ("breaking without a deployment profile", lambda r: r.update(classification="breaking-major"), "schema"),
            ("extending 1.3 instead of the locked 1.4", lambda r: r["parent"].update(version="1.3.0", tag="plugin-base-v1.3.0"), "parent"),
            ("whose Python SDK carries other IDL", lambda r: r["sdks"]["python"].update(host_projection_sha256="0" * 64), "idl-hash"),
            ("moving consumers before it qualifies", lambda r: r["consumer_pin"].update(pinned="1.5.0"), "consumer-pin"),
            ("claiming a later minor's slot", lambda r: r["candidate"].update(next_version="1.6.0"), "next-version")):
        forged = copy.deepcopy(record)
        change(forged)
        ctx.check(f"a handoff {label} is refused", rule in rules(sc.handoff_problems(forged, root)))
    retiring = copy.deepcopy(record)
    retiring["candidate"]["retired"] = ["tool.call"]
    ctx.check("a handoff that retires a stable method yet stays an additive minor is refused: its verdict is re-derived",
              "classification" in rules(sc.handoff_problems(retiring, root)))
    for label, change in (
            ("adds a method the candidate does not",
             lambda r: r["increment"]["methods"].append(dict(r["increment"]["methods"][0], name="fixture.extra"))),
            ("drops the field the candidate adds", lambda r: r["increment"]["fields"].clear()),
            ("claims a feature the candidate does not offer", lambda r: r["increment"]["features"].append("fixture.feature"))):
        forged = copy.deepcopy(record)
        change(forged)
        ctx.check(f"a handoff whose increment {label} is refused: its increment is re-derived",
                  "increment" in rules(sc.handoff_problems(forged, root)))
    for label, change in (
            ("names a zeroed generated.rs digest for its Rust SDK",
             lambda r: r["sdks"]["rust"]["generated"].update({"sdk/rust/src/generated.rs": "0" * 64})),
            ("drops a generated file from its Python SDK",
             lambda r: r["sdks"]["python"]["generated"].pop("sdk/python/yuki_plugin_sdk/generated.py")),
            ("adds a file the generator never wrote to its Rust SDK",
             lambda r: r["sdks"]["rust"]["generated"].update({"sdk/rust/src/extra.rs": "1" * 64}))):
        forged = copy.deepcopy(record)
        change(forged)
        ctx.check(f"a handoff that {label} is refused: both SDKs are generated again for its candidate",
                  "sdk" in rules(sc.handoff_problems(forged, root)))
    folder = ctx.working / "promotion"
    absent = qualified(record, *[{"status": "verified", "path": "absent-proof", "sha256": "0" * 64}] * 2)
    ctx.check("a handoff qualified on witnesses that do not exist is refused",
              "witness" in rules(sc.handoff_problems(absent, root, folder)))
    good = qualified(record, witness(folder, record, "producer-measurement"), witness(folder, record, "consumer-witness"))
    ctx.equal("a handoff qualified on a producer measurement and a consumer witness, each naming its candidate, its Host, "
              "both its SDKs and one consumer, is accepted", sc.handoff_problems(good, root, folder), [])
    for label, producer, consumer in (
            ("that did not pass", {"status": "FAIL"}, {}),
            ("naming another candidate", {"candidate_surface_sha256": "1" * 64}, {}),
            ("naming another Python SDK", {}, {"sdks": dict(record["sdks"], python=dict(
                record["sdks"]["python"], host_projection_sha256="2" * 64))}),
            ("naming a Rust SDK with another generated.rs", {"sdks": dict(record["sdks"], rust=dict(
                record["sdks"]["rust"], generated=dict(record["sdks"]["rust"]["generated"],
                                                       **{"sdk/rust/src/generated.rs": "0" * 64})))}, {}),
            ("naming only the SDKs' host projections", {}, {"sdks": {side: record["sdks"][side]["host_projection_sha256"]
                                                                     for side in ("rust", "python")}}),
            ("naming another initialize schema", {"handshake_sha256": "7" * 64}, {}),
            ("naming another Host than the other witness", {}, {"host": {"sha256": "3" * 64,
                                                                         "surface_sha256": record["candidate"]["surface_sha256"]}}),
            ("naming another consumer than the other witness", {}, {"consumer": {"id": "fixture-other", "package_sha256": "4" * 64}}),
            ("of the wrong kind", {"kind": "consumer-witness"}, {})):
        forged = qualified(record, witness(folder, record, "producer-measurement", producer),
                           witness(folder, record, "consumer-witness", consumer))
        ctx.check(f"a handoff qualified on a witness {label} is refused",
                  "witness" in rules(sc.handoff_problems(forged, root, folder)))
    zeroed = copy.deepcopy(record)
    zeroed["sdks"]["rust"]["generated"]["sdk/rust/src/generated.rs"] = "0" * 64
    forged = qualified(zeroed, witness(folder, zeroed, "producer-measurement"), witness(folder, zeroed, "consumer-witness"))
    ctx.check("a handoff qualified on witnesses that name its own zeroed generated.rs digest is refused: the record's "
              "SDKs are generated again first", "sdk" in rules(sc.handoff_problems(forged, root, folder)))
    changed = qualified(record, witness(folder, record, "producer-measurement"), witness(folder, record, "consumer-witness"))
    (folder / changed["promotion"]["consumer_witness"]["path"]).write_bytes(b"{}\n")
    ctx.check("a handoff qualified on a witness whose bytes differ from the digest it records is refused",
              "witness" in rules(sc.handoff_problems(changed, root, folder)))
    shipped = {kind: {path.relative_to(work / "candidate").as_posix(): sha(path.read_bytes())
                      for path in sorted((work / "candidate/sdk" / kind).rglob("*")) if path.is_file()}
               for kind in ("rust", "python")}
    ctx.equal("the handoff, and so each witness that must name its SDKs, carries the digest of every file of the Rust "
              "crate and the Python package generated for the candidate, hand-written ones included",
              {kind: record["sdks"][kind].get("files") for kind in shipped}, shipped)
    # The SDKs as the round before shipped them: lib.rs and connection.py as the released 1.4 crate and wheel hold
    # them, every generated file the same.
    planted = planter.copy()
    for path, (kind, member) in sc.HANDWRITTEN.items():
        shutil.copyfile({"rust": reproduction["crate"], "python": reproduction["wheel"]}[kind] / member, planted / path)
    target = ctx.working / "earlier-sdks"
    target.mkdir()
    earlier, _, _ = sc.handoff(planted, target, SELECTION)
    stale = qualified(record, witness(folder, earlier, "producer-measurement"), witness(folder, earlier, "consumer-witness"))
    ctx.check("a handoff qualified on witnesses made for another build of its SDKs, every generated file the same but "
              "the hand-written lib.rs and connection.py the released 1.4 ones, is refused",
              "witness" in rules(sc.handoff_problems(stale, root, folder)))
    for number, (label, selection) in enumerate((
            ("making a stable method new again", {"participation.feedback": {"new_method": True}}),
            ("adding a method the IDL lacks", {"fixture.absent": {"new_method": True}}),
            ("adding a field 1.4 already has",
             {"participation.feedback": {"fields": [["params", "properties", "allow_missing_proposal"]]}}))):
        target = ctx.working / f"refused-{number}"
        target.mkdir()
        ctx.rejects(f"a candidate {label} is refused before any SDK is generated", sc.Refused,
                    lambda s=selection, t=target: sc.handoff(root, t, s))
        ctx.equal(f"the refused candidate {label} leaves no SDK behind", list(target.iterdir()), [])
    target = ctx.working / "retiring"
    target.mkdir()
    breaking, _, _ = sc.handoff(root, target, SELECTION, retired=["tool.call"])
    ctx.check("a candidate that retires a stable method is a breaking-major handoff, needing a deployment profile",
              breaking["classification"] == "breaking-major" and breaking["candidate"]["next_version"] == "2.0.0"
              and "deployment_profile" in breaking and sc.handoff_problems(breaking, root) == [])
    target = ctx.working / "featured"
    target.mkdir()
    featured_record, _, _ = sc.handoff(featured, target, SELECTION)
    ctx.equal("a candidate whose initialize contract adds a feature hands it over as its feature increment, still a minor",
              (featured_record["increment"]["features"], featured_record["classification"],
               featured_record["candidate"]["next_version"]), (["fixture.feature"], "additive-minor", "1.5.0"))

    # -- the candidate's new capability is refused wherever it is not declared --------------------------------------
    candidate_rust, candidate_build, _ = rust_probe(ctx, work / "candidate/sdk/rust", steps + probe, "candidate")
    candidate_python = python_probe(ctx, work / "candidate/sdk/python", steps + probe, "candidate")
    for label, decisions in (("Rust", candidate_rust), ("Python", candidate_python)):
        ctx.check(f"the candidate {label} SDK still takes every recorded step of the released plugin",
                  all(d["ok"] for d in decisions[:tail])
                  and all(decisions[n].get("frame") == steps[n]["recorded"] for n in requests))
    outcome = lambda decisions, offset: [d["ok"] for d in decisions[offset:]]  # noqa: E731
    ctx.equal("the released 1.4 SDKs, Rust and Python, refuse to send the candidate's method whatever the Host "
              "declares, and keep the stable ones", (outcome(old_rust, 0), outcome(old_python, 0)),
              ([True, False, False, True, True, False, True, True, True, True],) * 2)
    ctx.equal("the candidate SDKs refuse its method where the 1.4 Host did not declare it, and send it once a Host does",
              (outcome(candidate_rust, tail), outcome(candidate_python, tail)),
              ([True, False, False, True, True, True, True, True, True, True],) * 2)
    ctx.check("the released 1.4 SDKs refuse a Host call the connection never declared and take the same frame, "
              "in its own direction, once the Host declares it",
              probe[2] == probe[7] and all((d[2]["ok"], d[7]["ok"], d[7].get("kind"), d[7].get("method"))
                                           == (False, True, "call", "tool.call") for d in (old_rust, old_python)))
    sent = [d[9].get("frame", {}).get("params", {}).get("sender_profile") for d in (old_rust, old_python)]
    ctx.equal("the released 1.4 SDKs send an inbound event carrying the candidate's field as it is: only the Host "
              "can refuse it", sent, [{"nickname": "n"}] * 2)
    ctx.check("the candidate's method, once declared, goes out as the frame the IDL describes",
              candidate_python[tail + 5].get("frame") == {"jsonrpc": "2.0", "id": 9003, "method": "forget.ack",
                                                          "params": probe[5]["params"]}
              and candidate_rust[tail + 5].get("frame") == candidate_python[tail + 5]["frame"])
    ctx.check("the candidate Rust and Python SDKs decide every step alike", same_decisions(candidate_rust, candidate_python))

    # -- an additive minor's new feature is offered, never required ---------------------------------------------
    # Built as a clock set back ten years would have it, its sources dated then, after the candidate crate of the same
    # name and version was built in the same target: the probe must still be this crate's own.
    past = time.time() - 10 * 365 * 86400
    for path in (featured / "sdk/rust").rglob("*"):
        os.utime(path, (past, past))
    with patched(time, time=lambda: past):
        featured_probe, _ = rust_build(ctx, featured / "sdk/rust", "featured")
    offering = [{"op": "offer", "binding": BINDING}]
    offers = {"rust": rust_run(ctx, featured_probe, offering, "featured")[0],
              "python": python_probe(ctx, featured / "sdk/python", offering, "featured")[0]}
    ctx.check("an SDK generated with an additive minor's new feature requires only initialize and offers the new "
              "feature, Rust and Python alike",
              all(d.get("ok") and [d["offer"]["required_features"], d["offer"]["optional_features"]]
                  == [["initialize"], ["fixture.feature"]] for d in offers.values())
              and offers["rust"]["offer"] == offers["python"]["offer"])
    frame = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": (offers["python"].get("offer") or {})}
    taking = [{"op": "accept", "binding": BINDING, "frame": frame}, {"op": "offer", "binding": BINDING}]
    replies = {"rust": rust_run(ctx, released_probe, taking, "released 1.4"),
               "python": python_probe(ctx, reproduction["wheel"], taking, "released 1.4")}
    ctx.equal("the released 1.4 SDKs, Rust and Python, take that offer and negotiate the 1.4 features without the new one",
              {side: ((d[0].get("reply") or {}).get("result") or {}).get("features") for side, d in replies.items()},
              {"rust": ["initialize"], "python": ["initialize"]})
    answering = [{"op": "answer", "binding": BINDING, "id": 1, "reply": replies["python"][0].get("reply")},
                 {"op": "accept", "binding": BINDING, "frame": frame},
                 {"op": "accept", "binding": BINDING, "frame": dict(frame, params=replies["python"][1].get("offer"))}]
    answers = {"rust": rust_run(ctx, featured_probe, answering, "featured"),
               "python": python_probe(ctx, featured / "sdk/python", answering, "featured")}
    ctx.equal("the featured SDKs take the released 1.4 answer with the 1.4 features, select the new feature between "
              "two featured peers, and answer a released 1.4 offer with the 1.4 features",
              {side: [d.get("features", ((d.get("reply") or {}).get("result") or {}).get("features")) for d in decisions]
               for side, decisions in answers.items()},
              {side: [["initialize"], ["fixture.feature", "initialize"], ["initialize"]] for side in ("rust", "python")})
    ctx.equal("the 1.4 contract takes a plain inbound event", sc.schema_errors(INBOUND, released["methods"]["gateway.inbound"]["params"]), [])
    ctx.equal("the 1.4 contract refuses an inbound event carrying the candidate's field, naming it, rather than dropping it",
              sc.schema_errors(dict(INBOUND, sender_profile={"nickname": "n"}), released["methods"]["gateway.inbound"]["params"]),
              ["$.sender_profile: is a field the contract does not declare"])
    ctx.equal("the candidate's contract takes that field", sc.schema_errors(
        dict(INBOUND, sender_profile={"nickname": "n"}), surface["methods"]["gateway.inbound"]["params"]), [])
    ctx.equal("the 1.4 contract refuses the candidate's method by name",
              sc.frame_problems([{"direction": "from_plugin", "frame": {"jsonrpc": "2.0", "id": 1, "method": "forget.ack",
                                                                          "params": probe[1]["params"]}}],
                                released["methods"], handshake), [(0, "forget.ack is not in the contract")])

    # -- what only the released 1.4 Host, run on this platform, can show ----------------------------------------
    prove_fetching(ctx, root)
    prove_admission(ctx, root)
    prove_relay(ctx)
    prove_lock_wait(ctx)
    host_run = released_host(ctx, lock, plugins)
    schema = read(root / sc.HANDOFF_SCHEMA)
    ctx.write("capability-handoff-schema.json", schema)
    ctx.write("capability-handoff.json", record)
    ctx.write("sdk-generated-diff.json", {
        "checkout": rows,
        "released_1.4_reproduction": reproduction["rows"],
        "candidate": {
            "selection": SELECTION, "surface_sha256": record["candidate"]["surface_sha256"],
            "files": [{"path": path, "reproduced_1.4_sha256": sha(reproduction["generated"][path]),
                       "candidate_sha256": sha(data), "equal": reproduction["generated"][path] == data}
                      for path, data in sorted(candidate_files.items())],
            "projection_increment": sc.projection_diff(reproduction["generated"]["sdk/rust/src/host-preview.json"],
                                                      rust_projection),
            "builds": {"released 1.4": released_build, "candidate": candidate_build}},
        "idl_mutations": mutations,
        "development_versions": development,
    })
    try:
        prove_released_host(ctx, sc, host_run, lock, plugins, released["methods"], handshake)
        ctx.equal("every released plugin's bytes for this platform ran on the released 1.4 Host: a receipt bound to "
                  "the locked Host, or a run in this check",
                  sorted(p["tag"] for p in plugins if p["on_latest"][HERE]["status"] not in RUN
                         and host_run["plugins"].get(p["tag"], {}).get("status") != "PASS"), [])
    finally:
        # Written whatever the verdict: the transcripts sit beside it under released-host/.
        for found in host_run["plugins"].values():
            found["frames"] = len(found.pop("rows", []))
        ctx.write("released-replay.json", {
            "wires": {name: {"frames": len(rows), "steps": len(sc.replay_steps(rows))} for name, rows in wires.items()},
            "steps": len(steps), "requests": len(requests),
            # What an SDK refused to send or take, apart from what the released Host refused once it had the call.
            "sdk_refused": {"released 1.4 rust": sum(not d["ok"] for d in released_rust),
                            "released 1.4 python": sum(not d["ok"] for d in released_python)},
            "host_refused": host_refusals,
            "capability": {"steps": probe, "released 1.4 rust": old_rust, "released 1.4 python": old_python,
                           "candidate rust": candidate_rust[tail:], "candidate python": candidate_python[tail:]},
            "feature": {"binding": BINDING, "featured offers": offers, "released 1.4 replies": replies,
                        "featured answers": answers},
            "released_host": host_run,
        })
    return lock
