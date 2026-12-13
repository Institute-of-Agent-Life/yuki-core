"""Run a card or the whole suite on the SSH test host, or in Docker on this Mac, inside its controlled roots.

python ci/windows.py CORE-NNN --out OUT          # Windows, one card
python ci/windows.py suite --out OUT             # Windows, every registered card
python ci/windows.py suite --linux --out OUT     # Linux x86_64, in the host's WSL CI distribution on D:
python ci/windows.py suite --linux-arm64 --out OUT       # Linux aarch64, in Docker on this Mac
python ci/windows.py EXT-NNN --repo CHECKOUT --out OUT   # another repository's card, any platform

Another repository's snapshot is its own checkout, with this runner under .yuki-runner/ and the
yuki-core files its ci/v4/core-tools.lock.json pins under .yuki-core-tools/, read from the pinned
commit's git objects here and checked against the lock. Its card runs in the same slot and K16 stage.

Every remote path comes from ci/v4/roots.json. The hashed source snapshot travels through the
host's transfer directory, never C:\\Users, under a fresh UUID. On the host the driver takes the
single build slot before it creates, unpacks or measures anything; keeps every cache, temporary
and target directory in the controlled root (CARGO_TARGET_DIR is shared between runs); measures
the whole host before, during and after the stage; and removes its snapshot and run directory.
It leaves two evidence files and reports their digests. They are deleted from the host only once
both are fetched here and match.

--linux-arm64 runs the same driver here, in the Mac's one build slot, for the Mac's linux-aarch64
platform: Docker stands in for SSH, and no snapshot travels: once the driver holds the slot it takes
the checkout into its run directory itself, as the launch fixed its identity. Each command runs in a
container of the image ci/v4/docker's recipe makes, removed when it ends, with its own filesystem and
the source read-only; every byte it writes lands in the platform's env root here, bind-mounted at its
own path, so K16 measures it. The lease names each container before it starts, so a card inside
inherits the slot, and the driver measures the Mac for it. Each stage records Docker's disk before
and after. Another repository's card also gets the tools the image does not carry (uv, Node and npm,
and OpenSSL's development files from Debian's packages), from the archives roots.json pins, unpacked
into the run's directory and mounted read-only.
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import posixpath
import queue
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

from source import digest, head, listed, source_identity

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ci/v4"))
import budget  # noqa: E402

HOST_CANDIDATES = {"CORE-026", "CORE-013", "CORE-015", "CORE-014", "CORE-032", "CORE-033", "CORE-034", "CORE-038",
                   "CORE-050", "CORE-036", "CORE-035", "CORE-051", "CORE-048", "CORE-058", "CORE-037", "CORE-055",
                   "CORE-057"}
# The repositories whose cards this runner carries, by card prefix: the name their slot takes, the
# wrapper a card runs from the root of their unpacked checkout, and the manifest status that passes.
# Another repository's manifest also names its card and the snapshot it ran from, in its own shape.
# Each manifest also declares its evidence files and their SHA-256, under "declares".
REPOS = {"CORE": {"slot": "core", "wrapper": "ci/check.py", "passes": "verified", "binds": None,
                  "declares": "artifacts"},
         "EXT": {"slot": "extensions", "wrapper": "ci/check.py", "passes": "PASS", "declares": "files",
                 "binds": lambda card, snapshot, m: m.get("task") == card and m.get("phase") == "acceptance"
                 and m.get("source_snapshot_sha256") == snapshot},
         "DESK": {"slot": "desktop", "wrapper": "build-tools/check-v41.mjs", "passes": "verified",
                  "declares": "artifacts",
                  "binds": lambda card, snapshot, m: m.get("card") == card
                  and (m.get("source") or {}).get("snapshot_sha256") == snapshot}}
CORE = ROOT  # the yuki-core checkout whose git objects hold the files another repository's lock pins
RUNNER, TOOLS = ".yuki-runner/", ".yuki-core-tools"  # where another repository's snapshot carries them
LOCK = "ci/v4/core-tools.lock.json"  # in another repository, the yuki-core commit and files it pins
RESERVED = (RUNNER.rstrip("/"), TOOLS, ".yuki-source.json")  # never a name of that repository's own


def plain(name):
    """A name as Windows unpacks it, for comparison: trailing dots and spaces dropped, case folded."""
    return name.rstrip(" .").casefold()


def reserved(name):
    """Whether a snapshot path unpacks on Windows into a name the runner adds: its first component,
    with "\\" a separator there, compared as Windows unpacks it."""
    return plain(re.split(r"[\\/]", name)[0]) in RESERVED


def undelivered(out, declared):
    """The evidence files a manifest declares that are not in out, a regular file inside it, with the
    SHA-256 it states. A manifest that declares none has delivered no evidence."""
    if not isinstance(declared, dict) or not declared:
        return ["its evidence list"]
    return [name for name, expected in declared.items()
            if not (out / name).resolve().is_relative_to(out.resolve()) or (out / name).is_symlink()
            or not (out / name).is_file() or digest((out / name).read_bytes()) != expected]


def prefetches(spec):
    """The Cargo.lock files, by path in the checkout, whose crates the runner fetches before a card's run builds
    offline: the root lock for a Rust card, and the lock a card names in "prefetch" for what its case builds, as
    CORE-074's probes build the SDK crates from sdk/rust/Cargo.lock. Any other card fetches nothing."""
    return (["Cargo.lock"] if spec.get("rust") else []) + ([spec["prefetch"]] if spec.get("prefetch") else [])


RUNNER_FILES = ("ci/windows.py", "ci/source.py", "ci/v4/budget.py", "ci/v4/inventory.py")  # drive()'s imports
# In an arm64 container: the run's tools folder, read-only. A fixed path, since the run's own names its lease,
# which a card refuses to hand its children on their PATH.
TOOLS_AT = "/yuki-v41/tools"
# In the tools' folder, the one tree the Debian packages among them unpack into, side by side as dpkg installs
# packages into one root: libssl-dev's libssl.so is a link to libssl3t64's libssl.so.3.
DEBIAN = "debian"
# Each tool's download: the longest one connect or read may block, the deadline for all of it, its read size, and
# the most redirects it follows.
TOOL_WAIT, TOOL_SECONDS, TOOL_BLOCK, TOOL_HOPS = 30, 600, 1 << 16, 5
MARK = "YUKI-V4-RUN "  # prefixes the driver's last line: its result and evidence digests
# wsl.exe matches its options and values on the raw command line, so they go unquoted: a quoted
# "--distribution" is not an option, and wsl.exe runs the whole line in the default distribution.
UNQUOTED = re.compile(r"[A-Za-z0-9._/:+-]+")

# Runs on the host with its own Python. It takes the slot before anything is unpacked, so the
# driver itself is imported from the verified snapshot, and it uses exactly the roots and policy the
# launcher used, checked against their digests. SETTINGS is filled in per run. On this Mac there is
# no snapshot: once the driver holds the slot it takes the checkout itself (take_checkout()), so it
# starts from the runner's own files alone, in the runner zip, checked the same way.
DRIVER = r'''
import hashlib, json, sys
S = json.loads(SETTINGS)


def sent(path, expected):
    with open(path, "rb") as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != expected:
        raise SystemExit(path + " is not what the launcher sent")
    return data


code = S.get("runner_zip") or S["snapshot"]
sent(code, S["runner_sha256"] if S.get("runner_zip") else S["zip_sha256"])
roots, policy = (json.loads(sent(S[name + "_path"], S[name + "_sha256"])) for name in ("roots", "policy"))
sys.path[:0] = [code + "/" + S["runner"] + "ci/v4", code + "/" + S["runner"] + "ci"]
import windows
sys.exit(windows.drive(S, roots, policy))
'''


def repository(card):
    """The REPOS entry a card belongs to by its prefix, or None; the suite is yuki-core's."""
    return REPOS["CORE"] if card == "suite" else REPOS.get(card.split("-", 1)[0])


def card_command(card, out, python=sys.executable):
    """How another repository's card runs from the root of its unpacked checkout."""
    wrapper = REPOS[card.split("-", 1)[0]]["wrapper"]
    return [python if wrapper.endswith(".py") else "node", wrapper, card, "--out", str(out)]


def image_tag(recipe):
    """The image a Docker platform's recipe makes, named by the recipe's own digest."""
    return "yuki-v41/linux-arm64:" + digest(recipe)[:12]


docker = budget.docker  # one docker command on this Mac; its output as text


def image_problems(info, platform):
    """What keeps an image, as docker image inspect describes it, from running a card: an OS or
    architecture other than platform's, or a volume its configuration declares, which Docker would
    make on its own disk, outside every root K16 measures."""
    problems = []
    if f"{info.get('Os')}/{info.get('Architecture')}" != platform:
        problems.append(f"it is {info.get('Os')}/{info.get('Architecture')}, not {platform}")
    if (info.get("Config") or {}).get("Volumes"):
        problems.append("it declares the volumes " + ", ".join(sorted(info["Config"]["Volumes"])))
    return problems


def accepted_image(sealed, recipe):
    """The image the recipe's tag names, as docker image inspect describes it, once that shows it is
    for the platform, declares no volume and is the one image.py made from this recipe and accepted: a
    failed acceptance leaves the tag, and docker tag can point it at any image. Raises ValueError naming
    what is wrong."""
    tag = image_tag(recipe)
    try:
        info = json.loads(docker("image", "inspect", tag))[0]
    except (OSError, RuntimeError, ValueError, IndexError) as error:
        raise ValueError(f"no image {tag}: {error}") from None
    problems = image_problems(info, sealed["platform"])
    try:
        record = json.loads(budget.expand(sealed["accepted"]).read_bytes())
    except (OSError, ValueError):
        record = {}
    if (record.get("image"), record.get("id"), record.get("recipe_sha256")) != (tag, info.get("Id"), digest(recipe)):
        problems.append("it is not the image ci/v4/docker/image.py made from this recipe and accepted")
    if problems:
        raise ValueError(f"{tag} cannot run a card: " + "; ".join(problems))
    return info


def tree(name, tool):
    """The folder of the tools' folder that tool, named name, unpacks into: the Debian packages' shared tree for a
    Debian package, a folder of its own for any other archive."""
    return DEBIAN if tool["archive"].endswith(".deb") else name


def tool_pins(tools):
    """tools (a platform's docker.tools in roots.json), each checked: a name, and a bin folder and the paths of the
    variables it sets (env), any it has, each one path, with no colon a search path would read as a second, that
    stays in its folder; no variable PATH, which the runner puts together, or one another tool sets; and its archive's
    SHA-256, length and regular files' unpacked bytes pinned. Raises ValueError at the first that is not."""
    setters = {}
    for name, tool in tools.items():
        if not re.fullmatch(r"[a-z0-9-]+", name) or any(
                path.startswith("/") or ".." in path.split("/") or ":" in path
                for path in [tool.get("bin", ""), *(tool.get("env") or {}).values()]):
            raise ValueError(f"the tool {name} would unpack, run or point outside the tools' folder")
        for key in tool.get("env") or {}:
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) or key == "PATH":
                raise ValueError(f"the tool {name} sets {key}, which is no variable it may set")
            if setters.setdefault(key, name) != name:
                raise ValueError(f"the tools {setters[key]} and {name} both set {key}")
        if not re.fullmatch(r"[0-9a-f]{64}", str(tool.get("sha256"))) or not all(
                type(tool.get(key)) is int and tool[key] > 0 for key in ("bytes", "unpacked")):
            raise ValueError(f"roots.json pins no SHA-256, length and unpacked bytes for the tool {name}")
    return tools


class Unfollowed(urllib.request.HTTPRedirectHandler):
    """Hands each redirect back as it came, its body unread, for fetch() to follow."""

    def http_error_302(self, req, fp, code, msg, headers):
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def fetch(address, blocks, stop):
    """Puts on blocks each block of address's body, then None, or else the error that stopped it. Each redirect is
    followed only to an HTTPS address, at most TOOL_HOPS of them, its own body closed unread. It runs in a thread
    of its own, so that download() waits on whatever blocks here, a name lookup, a connection, headers or a read,
    no longer than its deadline. Once stop is set it ends at its next step; a connection or a read waits at most
    TOOL_WAIT. It writes no file."""
    def put(item):
        while not stop.is_set():
            with contextlib.suppress(queue.Full):
                blocks.put(item, timeout=0.1)
                return True
        return False
    try:
        opener = urllib.request.build_opener(Unfollowed)
        for _ in range(TOOL_HOPS + 1):
            if stop.is_set():
                return
            if urllib.parse.urlsplit(address).scheme != "https":
                raise RuntimeError(f"{address} is not an HTTPS address: it is not fetched")
            with opener.open(address, timeout=TOOL_WAIT) as response:
                if response.status in (301, 302, 303, 307, 308):  # closed unread as the with ends
                    if not response.headers.get("Location"):
                        raise RuntimeError(f"{address} redirects to no address")
                    address = urllib.parse.urljoin(address, response.headers["Location"])
                    continue
                while block := response.read1(TOOL_BLOCK):
                    if not put(block):
                        return
                put(None)
                return
        raise RuntimeError(f"{address} is more than {TOOL_HOPS} redirects away")
    except Exception as error:
        put(error)


def download(name, tool, path):
    """path, made here and open at its start, holding tool's archive once its bytes are the length and
    SHA-256 roots.json pins: fetched over HTTPS alone, each redirect included, within TOOL_SECONDS of
    the first request, whatever blocks, and never written past that length. Whatever stops it short
    closes and removes the file."""
    deadline = time.monotonic() + TOOL_SECONDS
    blocks, stop = queue.Queue(maxsize=8), threading.Event()
    handle = open(path, "x+b")  # nothing was there, a link included
    try:
        threading.Thread(target=fetch, args=(tool["archive"], blocks, stop), daemon=True).start()
        hashed, written = hashlib.sha256(), 0
        while True:
            left = deadline - time.monotonic()
            try:
                if left <= 0:
                    raise queue.Empty
                block = blocks.get(timeout=left)
            except queue.Empty:
                raise RuntimeError(f"the {name} archive {tool['archive']} was not fetched within "
                                   f"{TOOL_SECONDS} seconds") from None
            if isinstance(block, Exception):
                raise RuntimeError(f"the {name} archive {tool['archive']} was not fetched: {block}") from block
            if block is None:
                break
            if written + len(block) > tool["bytes"]:
                raise RuntimeError(f"the {name} archive {tool['archive']} runs past the {tool['bytes']} bytes "
                                   "roots.json pins")
            written += len(block)
            hashed.update(block)
            handle.write(block)
        if (written, hashed.hexdigest()) != (tool["bytes"], tool["sha256"]):
            raise RuntimeError(f"the {name} archive {tool['archive']} has {written} bytes with the SHA-256 "
                               f"{hashed.hexdigest()}, not the {tool['bytes']} with the {tool['sha256']} roots.json "
                               "pins: nothing of it is unpacked or run")
        handle.seek(0)
        return handle
    except BaseException:
        handle.close()
        path.unlink(missing_ok=True)
        raise
    finally:
        stop.set()


def allocation_unit(path):
    """The allocation unit of the volume at path, by which K16 counts a file; 4096 where the platform cannot say
    (native Windows' Python has no statvfs), which only its unit tests reach."""
    return os.statvfs(path).f_frsize if hasattr(os, "statvfs") else 4096


def allocated(size, unit):
    """What a file of size bytes takes on a volume that allocates whole units of unit bytes, as K16 counts it."""
    return -(-size // unit) * unit


def unpacking(archive, tool):
    """What archive, the verified file of tool's archive, installs, as a tar archive: the archive itself, or a Debian
    package's data member, read out of its ar archive as dpkg reads it. debian-binary comes first, and gives format
    2.x on its first line; each member's length is ASCII decimal digits, and the member with its padding to an even
    length ends within the verified file; a control member comes before the data member, the one named data.tar, or
    data.tar with a compression's suffix that tarfile opens, which is read whole. A package's control member, which
    holds its maintainer scripts, is never read, so nothing of it is unpacked or run."""
    address = tool["archive"]
    if not address.endswith(".deb"):
        return tarfile.open(fileobj=archive)
    compressions = {"data.tar": "", "data.tar.gz": "gz", "data.tar.xz": "xz", "data.tar.lzma": "xz",  # xz reads both
                    "data.tar.bz2": "bz2", "data.tar.zst": "zst"}
    if archive.read(8) != b"!<arch>\n":
        raise RuntimeError(f"{address} is no Debian package: it is not an ar archive")
    first, control = True, False
    while len(header := archive.read(60)) == 60 and header[58:] == b"`\n":  # name, ..., size, end
        name, length = header[:16].rstrip(b" "), header[48:58].strip(b" ")
        name = (name[:-1] if name.endswith(b"/") else name).decode("ascii", "replace")  # GNU ar ends a name with /
        if first and name != "debian-binary":
            raise RuntimeError(f"{address} is no Debian package: its first member is {name}, not debian-binary")
        if not length.isdigit() or archive.tell() + int(length) + int(length) % 2 > tool["bytes"]:
            raise RuntimeError(f"{address}'s member {name} gives its length as {length.decode('ascii', 'replace')}, "
                               f"which does not end within the {tool['bytes']} bytes verified: nothing of it is "
                               "unpacked")
        size = int(length)
        if first:  # its first line, the format's version: dpkg reads 2.x
            version = archive.read(size).split(b"\n")[0]
            if not re.fullmatch(rb"2\.[0-9]+", version):
                raise RuntimeError(f"{address} is a Debian package of format {version.decode('ascii', 'replace')}, "
                                   "not 2.x: nothing of it is unpacked")
            archive.seek(size % 2, os.SEEK_CUR)
            first = False
            continue
        control = control or name == "control.tar" or name.startswith("control.tar.")
        if name in compressions:
            if not control:
                raise RuntimeError(f"{address}'s {name} comes before its control member: nothing of it is unpacked")
            compression = compressions[name]
            if compression and compression not in tarfile.TarFile.OPEN_METH:
                raise RuntimeError(f"this Python's tarfile cannot open {address}'s {name}: nothing of it is unpacked")
            data = archive.read(size)
            if len(data) != size:
                raise RuntimeError(f"{address}'s {name} ends after {len(data)} of its {size} bytes: nothing of it is "
                                   "unpacked")
            return tarfile.open(fileobj=io.BytesIO(data), mode="r:" + compression)
        archive.seek(size + size % 2, os.SEEK_CUR)  # each member starts at an even offset
    raise RuntimeError(f"{address} holds no data member: nothing of it is unpacked")


def fetch_tools(tools, into, unit, room):
    """Each archive of tools (as tool_pins() passed them) downloaded into into and verified, and only once
    every one is, and every name still holds the very file its download wrote, every archive's member table
    read: each archive's regular files must be the bytes roots.json pins; each member must be a file, not sparse, a
    folder or a symbolic link whose name stays in its folder within the longest path the volume takes, and a link
    must climb only first, and no further than its folder; in a folder archives share, no path may be carried twice
    but as a folder, and nothing may lie under another's file or link; and all of their files, each rounded up to
    unit, the volume's allocation unit, must fit in room(), what H leaves them as they unpack. Only then is each
    unpacked from the file it verified into its folder (tree()), made here, and each of its links and files must
    then be there as the archive holds it; the archives go once all are unpacked. Nothing is opened, let alone run,
    from an archive that is not the one pinned."""
    budget.make_real_dir(into)
    with contextlib.ExitStack() as held:
        archives = {name: held.enter_context(download(name, tool, into / (name + ".download")))
                    for name, tool in tools.items()}
        for name, archive in archives.items():
            try:
                kept = os.path.samestat(os.lstat(into / (name + ".download")), os.fstat(archive.fileno()))
            except FileNotFoundError:
                kept = False
            if not kept:  # the file it verified would be held open with no name K16 can count: closed as this raises
                raise RuntimeError(f"the {name} archive's file was replaced after its download was verified: "
                                   "nothing of it is unpacked")
        bundles = {name: held.enter_context(unpacking(archive, tools[name])) for name, archive in archives.items()}
        files = {name: [member.size for member in bundle.getmembers() if member.isreg()]
                 for name, bundle in bundles.items()}
        for name, sizes in files.items():
            if sum(sizes) != tools[name]["unpacked"]:  # the precheck counted the pin
                raise RuntimeError(f"the {name} archive unpacks {sum(sizes)} bytes of files, not the "
                                   f"{tools[name]['unpacked']} roots.json pins: nothing of the tools is unpacked")
        # Every member by its path in its folder, as the Mac's volume compares names, ignoring case and Unicode
        # normalization: as dpkg refuses a package that would overwrite another's file in the root they share. A
        # hard link is refused, since where the volume cannot make one tarfile writes a copy the budget never
        # counted, and so is a sparse file, whose parts tarfile writes where its map says, past its length too,
        # before it cuts the file back; a name that is absolute or climbs, since tarfile makes the folders above a
        # member by its name as written, even one that climbs out of the run and back in; and a name that makes a
        # path longer than the volume takes, before the walk of the folders above it.
        longest = os.pathconf(into.parent, "PC_PATH_MAX") if hasattr(os, "pathconf") else 4096  # Windows: tests only
        paths = {}
        for name, bundle in bundles.items():
            name_room = longest - len(os.fsencode(str(into / tree(name, tools[name])))) - 1
            for member in bundle.getmembers():
                if member.issparse() or not (member.isreg() or member.isdir() or member.issym()):
                    raise RuntimeError(f"the {name} archive's {member.name} is a hard link, a sparse file, a device "
                                       "or a pipe, no plain file, folder or symbolic link: nothing of the tools is "
                                       "unpacked")
                if member.name.startswith("/") or ".." in member.name.split("/"):
                    raise RuntimeError(f"the {name} archive's {member.name} is absolute or climbs: nothing of the "
                                       "tools is unpacked")
                if len(os.fsencode(member.name)) >= name_room:
                    raise RuntimeError(f"the {name} archive's {member.name[:80]}... makes a path longer than the "
                                       f"{longest} bytes the volume takes: nothing of the tools is unpacked")
                path = (tree(name, tools[name]),
                        unicodedata.normalize("NFD", posixpath.normpath(member.name)).casefold())
                owner, kept = paths.setdefault(path, (name, member))
                if kept is not member and not (kept.isdir() and member.isdir()):
                    raise RuntimeError(f"the {owner} and {name} archives both carry {member.name}: nothing of the "
                                       "tools is unpacked")
        for (folder, path), (name, member) in paths.items():  # each path once, and every link
            above = None
            for part in [".", *path.split("/")[:-1]] if path != "." else []:  # each folder above it, one at a time
                above = part if above in (None, ".") else f"{above}/{part}"
                owner, over = paths.get((folder, above), (None, None))
                if over is not None and not over.isdir():  # extraction would write through it
                    raise RuntimeError(f"the {name} archive's {member.name} lies under the {owner} archive's "
                                       f"{over.name}, no folder: nothing of the tools is unpacked")
            if member.issym():  # its target climbs only first, out of no more folders than hold the link
                parts = [part for part in member.linkname.split("/") if part not in ("", ".")]
                climbs = next((at for at, part in enumerate(parts) if part != ".."), len(parts))
                if member.linkname.startswith("/") or ".." in parts[climbs:] or climbs > path.count("/"):
                    raise RuntimeError(f"the {name} archive's link {member.name} leads to {member.linkname}, which "
                                       "climbs out of its folder or after it descends: nothing of the tools is "
                                       "unpacked")
        taken = sum(allocated(size, unit) for sizes in files.values() for size in sizes)
        left = room()
        if taken > left:
            raise RuntimeError(f"the tools' files take {taken} bytes in whole {unit}-byte units, more than the {left} "
                               "H leaves them now: nothing of them is unpacked")
        for folder in dict.fromkeys(tree(name, tool) for name, tool in tools.items()):
            (into / folder).mkdir()  # anything there already, a link included, is refused
        for name, bundle in bundles.items():  # nothing outside its folder, no device or owner
            bundle.extractall(into / tree(name, tools[name]), filter="data")
        # Where the volume will not make a link, tarfile copies what it leads to, bytes the budget never counted, or,
        # when that is in another archive, passes over it without a word: each link and file is looked for now.
        for name, bundle in bundles.items():
            for member in bundle.getmembers():
                at = into / tree(name, tools[name]) / member.name
                try:
                    found = os.lstat(at)
                except OSError:
                    found = None
                if member.issym():
                    made = found is not None and stat.S_ISLNK(found.st_mode) and (
                        posixpath.normpath(os.readlink(at)) == posixpath.normpath(member.linkname))
                else:
                    made = member.isdir() or (found is not None and stat.S_ISREG(found.st_mode)
                                              and found.st_size == member.size)
                if not made:
                    raise RuntimeError(f"the {name} archive's {member.name} is not there as the archive holds it, a "
                                       "link the volume would not make, copied or passed over: no card runs with the "
                                       "tools")
    for name in tools:
        (into / (name + ".download")).unlink()


def tool_env(tools, path, taken):
    """What tools (as tool_pins() passed them) set in a container that sees them at TOOLS_AT: each bin folder first
    on its PATH, before path, the image's own, and each variable a tool sets, a path in the folder it unpacked into.
    Raises ValueError for a variable in taken, those the runner and the policy set, or any YUKI_ one, the runner's
    own."""
    for name, tool in tools.items():
        for key in tool.get("env") or {}:
            if key in taken or key.startswith("YUKI_"):
                raise ValueError(f"the tool {name} sets {key}, which the runner sets itself")

    def seen(name, at):
        return f"{TOOLS_AT}/{tree(name, tools[name])}/{at}"
    return {"PATH": ":".join([seen(name, tool["bin"]) for name, tool in tools.items() if "bin" in tool] + [path]),
            **{key: seen(name, at) for name, tool in tools.items() for key, at in (tool.get("env") or {}).items()}}


def masked(argv, token):
    """A docker run line as a record may show it: each --env value masked, since they carry the lease's
    token and the home directory, the token masked too where it names the run's directory, and every
    path written portably."""
    shown = [arg.partition("=")[0] + "=<masked>" if at and argv[at - 1] == "--env" else arg
             for at, arg in enumerate(argv)]
    return budget.public(shlex.join(shown), token)


def docker_disk(settings):
    """What Docker holds on the Mac: Docker.raw's allocated bytes, as du counts them (the file is sparse,
    so its length says nothing), docker system df, and v4.1's containers."""
    raw = Path(budget.expand_text(settings["raw"]))
    try:
        return {"docker_raw_bytes": raw.stat().st_blocks * 512,
                "system_df": [json.loads(line) for line in docker("system", "df", "--format", "{{json .}}").splitlines()
                              if line.strip()],
                "containers": docker("ps", "-a", "--filter", "name=yuki-v41-", "--format", "{{.Names}}").split()}
    except (OSError, ValueError, RuntimeError) as error:  # recorded, never read as zero
        return {"error": budget.portable(str(error))}


def core_tools(lock, core):
    """{path: bytes} of every yuki-core file lock pins, given as the bytes of another repository's LOCK as its
    source identity fixed them, read from the pinned commit's git objects in core, never from its working tree,
    each checked against the SHA-256 the lock states."""
    lock = json.loads(lock)
    if not re.fullmatch(r"[0-9a-f]{40}", str(lock.get("commit"))) or not lock.get("files"):
        raise ValueError("the lock does not pin a full yuki-core commit and its files")
    kind = subprocess.run(["git", "--no-optional-locks", "-C", str(core), "cat-file", "-t", lock["commit"]],
                          capture_output=True, text=True)
    if kind.returncode or kind.stdout.strip() != "commit":
        raise ValueError(f"yuki-core holds no commit {lock['commit']}")
    files = {}
    for path, expected in sorted(lock["files"].items()):
        if not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*", path) or ".." in path.split("/"):
            raise ValueError("the lock names a path outside yuki-core: " + path)
        blob = subprocess.run(["git", "--no-optional-locks", "-C", str(core), "cat-file", "blob",
                               lock["commit"] + ":" + path], capture_output=True)
        if blob.returncode or digest(blob.stdout) != expected:
            raise ValueError(f"yuki-core {lock['commit']} holds no {path} with the SHA-256 the lock pins")
        files[path] = blob.stdout
    return files


def snapshot_sha256(files):
    """On this Mac, where no snapshot is packed, the SHA-256 a run announces for its snapshot: of its files' own,
    {path: sha256}, by path."""
    return digest(json.dumps(files, sort_keys=True).encode())


def source_record(source):
    """The bytes of .yuki-source.json, the record of source, a source identity, that take_checkout() writes."""
    return json.dumps(source, ensure_ascii=False).encode()


def take_checkout(S, checkout):
    """On this Mac, once the run holds the slot: write into checkout, in the run's own directory, each file of the
    source identity the launch fixed in S["source"], read once from the launcher's checkout and written only when
    it has the SHA-256 that identity states, and the record naming them; for another repository also the runner's
    files, from the runner zip whose SHA-256 the launch fixed, and the yuki-core files its LOCK pins, as the bytes
    read here fix it. Raises ValueError naming what changed when the checkout no longer is what the identity says:
    the files git lists (source.listed()) or its commit, branch or dirtiness (source.head()), before any file is
    read; else the first file that is no longer a regular file, opened without following a link or waiting for a
    FIFO's writer, or whose bytes differ; before it writes a file whose length is not the one the launch fixed for it
    in S["sizes"], which the precheck counted; and when the files written are not the snapshot whose SHA-256 the
    launch announced (S["zip_sha256"]), which the card is told."""
    taken = {}  # {path: sha256} of each file written but the record

    def write(name, data):
        path = checkout / name
        if not path.resolve().is_relative_to(checkout.resolve()):
            raise ValueError("snapshot path escapes the run directory")
        if len(data) != S["sizes"].get(name):  # never a byte the precheck did not count
            raise ValueError(f"{name} has {len(data)} bytes, not the {S['sizes'].get(name)} the launch fixed")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        taken[name] = digest(data)
    repo, fixed, lock = Path(S["repo"]), S["source"], None
    changed = [key for key, value in head(repo).items() if value != fixed[key]]
    changed += sorted(set(listed(repo)) ^ set(fixed["files"]))
    for name, expected in fixed["files"].items():
        if changed:  # refused at the first difference, before another file is read
            break
        try:  # never through a link, nor waiting for a writer: read only once fstat says it is a regular file
            with open(os.open(repo / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
                data = file.read() if stat.S_ISREG(os.fstat(file.fileno()).st_mode) else None
        except OSError:
            data = None
        if data is None or digest(data) != expected:
            changed.append(name)
        else:
            write(name, data)
            lock = data if name == LOCK else lock
    if changed:
        raise ValueError("the checkout changed while the run waited for the slot: " + ", ".join(dict.fromkeys(changed)))
    if S["runner"]:  # another repository's: yuki-core's runner and tools travel with it
        runner = Path(S["runner_zip"]).read_bytes()
        if digest(runner) != S["runner_sha256"]:
            raise ValueError(S["runner_zip"] + " is not what the launcher sent")
        with zipfile.ZipFile(io.BytesIO(runner)) as bundle:
            for name in bundle.namelist():
                write(name, bundle.read(name))
        for name, data in core_tools(lock, Path(S["core"])).items():
            write(TOOLS + "/" + name, data)
    if snapshot_sha256(taken) != S["zip_sha256"]:
        raise ValueError("the files the run took are not the snapshot its launch announced")
    (checkout / ".yuki-source.json").write_bytes(source_record(fixed))


def drive(S, roots, policy, measure=None):
    """The host side of one run: take the slot, then measure, unpack and run in one K16 stage, with
    the roots and policy the launcher sent; the run's own processes read the same files. Prints MARK
    and its result as the last line. Exits 0 only when the card or suite and the K16 stage both pass."""
    snapshot = Path(S["snapshot"])
    cfg = budget.host(roots, S["host"], workspace=S.get("workspace"), platform=S["platform"])
    spec = roots["hosts"][S["host"]]["platforms"][S["platform"]]
    sealed = spec.get("docker")  # the platform runs in Docker on this host, which holds the slot for it
    kind = repository(S["card"])
    tools = (sealed or {}).get("tools") if kind is not REPOS["CORE"] else None  # yuki-core's cards run none
    root = cfg["controlled_root"]
    env_root = cfg["env_root"]
    transfer = cfg["platforms"][S["platform"]]["transfer"]
    evidence = {"out": transfer / (S["run_id"] + "-out.zip"), "k16": transfer / (S["run_id"] + "-k16.json")}
    lease = budget.Lease(cfg["lock"], kind["slot"] + ":" + S["card"], policy, cfg)
    on_disk = measure or (lambda: budget.observe_host(cfg))
    result, started, disk, memory_left = {}, [], {}, {}
    # Containers run one at a time, each its own measurement (docked()). running names the one that may hold a tmpfs
    # now, with most, the largest walk of the disk since the time its next tmpfs value covers opened; incomplete says
    # why a value of one could not be judged; recording, how the stage records a judged final record (observing=).
    running, incomplete, recording = {}, [], []
    measuring = threading.Lock()  # one walk and the question after it at a time

    def gone():  # the running container is gone, and its tmpfs with it; one may outlive a docker run that raised
        try:
            return running.get("name") not in budget.slot_containers(lease.slot)
        except (OSError, RuntimeError):
            return False

    def observation(mounts, disk, **marks):
        parts = {name: 0 for name in sealed["tmpfs"]}
        parts.update({name: int(bytes_) for name, bytes_ in mounts.items()})
        return {"bytes": disk + sum(parts.values()), "tmpfs_bytes": sum(parts.values()), "tmpfs": parts, **marks}

    def judged(name, held, disk, **marks):
        """held, what name's mounts held (an answer, or its final record), with disk: an observation. What a value
        with a mount the container could not read holds is judged, and K16 is incomplete (budget.larger())."""
        mounts = {key: int(part) for key, part in held["mounts"].items()}
        if sum(mounts.values()) != held["bytes"] or min(mounts.values(), default=0) < 0:
            raise ValueError("its mounts do not add up to its bytes")
        if held.get("incomplete"):
            incomplete.append(f"{name} could not measure its memory mounts whole: {held['incomplete']}")
        return observation(mounts, disk, **marks)

    def observe():
        """The host, and in Docker what the running container holds in memory, each tmpfs apart, which only the
        container can measure: K16 counts it as it counts the disk. The container answers with the most its mounts
        held since its previous answer, judged with the largest walk since then, this one included."""
        if not sealed:
            return on_disk()
        with measuring:
            total = on_disk()
            if not running:
                return observation({}, total)
            running["most"] = max(running["most"], total)
            held = budget.ask(run / "observer", budget.MEMORY, timeout=900, gone=gone)
            if held is None:  # gone without an answer: what it held since its last one is in its final record
                return observation({}, total)
            seen = judged(running["name"], held, running["most"])
            running["most"] = total  # the time its next value covers opens at this walk
            return seen

    def docked(line, **options):
        """One docker run of line (container()), its own measurement: it opens with a walk of the disk, and each
        answer its container gives is judged with the largest walk since its previous one (observe()). Once it
        returns, close() judges its final record at once, before anything else starts. The close waits for any
        question in flight, so each question is answered by the container that ran when it was asked. A docker run
        that raised may leave its container running: it is asked for until stopped() ends it."""
        name = line[line.index("--name") + 1]
        with measuring:
            running.update(name=name, most=on_disk())
        ended = False
        try:
            done = budget.execute(line, **options)
            ended = True
        finally:
            close(name, ended)
        return done

    def close(name, ended):
        """name's final record, what its mounts held since its last answer, judged with the largest walk since that
        answer, a walk taken now, right after it ended, included: an observation of its own, recorded at once. A
        docker run that raised, a record that carries an error, is missing or cannot be read, or a walk that
        fails, leaves K16 incomplete, and nothing of that container's final record is judged."""
        with measuring:
            if not ended:  # its docker run raised: its container may still run, so its record is not of its end
                incomplete.append(f"{name}: its docker run raised, so its final record is not judged")
                return
            most = running["most"]
            running.clear()
            try:
                most = max(most, on_disk())
            except Exception as error:  # nothing is judged without the walk after its end
                incomplete.append(f"{name}: the disk could not be walked once it ended: {error}")
                return
            try:
                left = memory_left[name] = json.loads((run / "observer" / (name + ".memory.json")).read_bytes())
                if "error" in left or "error" in left["final"]:  # what it could not measure, beside what it did
                    raise ValueError(f"it carries an error: {left.get('error', left['final'].get('error'))}")
                seen = judged(name, left["final"], most, final=name)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                incomplete.append(f"{name} left no final record of its memory mounts that can be judged: "
                                  f"{type(error).__name__}: {error}")
                return
            recording[0](seen)
    try:
        lease.acquire(timeout=S.get("wait_seconds", 6 * 3600))
        if sealed:  # acquire() removed every container an earlier holder of the slot started, or could not say
            disk["before"], disk["cleared"] = docker_disk(sealed), lease.containers
            if "error" in (lease.containers or {}):
                raise RuntimeError("Docker cannot say that no container of this slot is left, so none starts: "
                                   + lease.containers["error"])
        controlled = budget.controlled_env(policy, root, env_root)
        run = root / "runs" / lease.token  # named by its holder: reclaim keeps only the current one
        checkout = run / "src" if sealed else run  # a container's read-only source, beside what it writes
        out = run / "out"

        def stage():
            if sealed:
                # The switch has run and no container has started: the host now plus the growth an arm64 suite
                # was measured to add must stay within H, or the run is refused before anything starts. A card,
                # yuki-core's or another repository's, starts as cold as the suite, so the suite's growth bounds it,
                # unless the roots plan the card's own (docker.card_growth), or else its repository's, under the
                # card's prefix: another repository's card builds far less than the suite, and the full checkout it
                # runs from leaves no room for the suite's. The plan is raised to what is known now the run will
                # add: the files take_checkout() writes, and each tool's archive beside its unpacked files, all on
                # the host at once before the card starts.
                plans = sealed.get("card_growth") or {}
                own = (plans.get(S["card"]) or plans.get(S["card"].split("-", 1)[0])) if S["mode"] == "card" else None
                growth = (own or sealed.get("suite_growth") or {}).get("bytes")
                if not isinstance(growth, int) or isinstance(growth, bool) or growth <= 0:
                    raise RuntimeError("the roots give this platform no planned growth (docker.suite_growth), "
                                       "so a run cannot be checked against H and does not start")
                # K16 counts a file by what the volume allocates for it, whole units, so each file here rounds up
                # the same way; a tool's files as a whole, until fetch_tools() reads its archive's member table. Each
                # file of the checkout counts at the length the launch fixed for it (S["sizes"]), and take_checkout()
                # writes none at another length; its record counts as it will be written.
                unit = allocation_unit(root)
                taken = sum(allocated(size, unit) for size in [*S["sizes"].values(), len(source_record(S["source"]))])
                pins = tool_pins(tools or {})
                archives = sum(allocated(tool["bytes"], unit) for tool in pins.values())
                fetched = archives + sum(allocated(tool["unpacked"], unit) for tool in pins.values())
                try:
                    checked = budget.precheck(cfg, max(growth, taken + fetched), policy, measure=on_disk)
                except budget.Refused as refused:
                    checked = refused.record
                result["precheck"] = dict(checked, planned_from={"roots": growth, "snapshot": taken,
                                                                 "tools": fetched})
                if checked["status"] != "pass":
                    raise budget.Refused(result["precheck"])
                # What the tools' unpacked files may take, each rounded up, once fetch_tools() reads their sizes:
                # what H leaves then, measured again with the checkout and archives on disk, or what the precheck's
                # arithmetic leaves, whichever is less. The host may grow meanwhile, by the precheck's own record.
                counted = checked["pre_stage"] + taken + archives
                room = lambda: policy["hard_limit_bytes"] - max(int(on_disk()), counted)  # noqa: E731
            budget.make_real_dir(checkout)
            if S.get("source"):  # this Mac's: the checkout as the run started, read now that the run holds the slot
                take_checkout(S, checkout)
            else:
                with zipfile.ZipFile(snapshot) as bundle:
                    for member in bundle.infolist():
                        if not (checkout / member.filename).resolve().is_relative_to(checkout.resolve()):
                            raise ValueError("snapshot path escapes the run directory")
                    bundle.extractall(checkout)
            source_identity(checkout)
            python = "python3" if sealed else sys.executable
            if sealed:  # the image's own PATH and toolchain; the host's paths reach it at the same paths
                env = dict(controlled, **budget.toolchain_env(cfg), HOME=str(Path.home()), LANG="C.UTF-8",
                           PYTHONDONTWRITEBYTECODE="1", YUKI_V4_WORKSPACE=S["workspace"],
                           YUKI_V4_OBSERVER=str(run / "observer"))
            else:
                env = dict(os.environ, **controlled, **budget.toolchain_env(cfg))
            env.update(YUKI_V4_HOST=S["host"], YUKI_V4_LEASE=lease.token, YUKI_V4_ROOTS_PATH=S["roots_path"],
                       YUKI_V4_POLICY_PATH=S["policy_path"])
            if kind is not REPOS["CORE"]:  # the carried yuki-core files, checked again by the card's own loader
                env.update(YUKI_CORE_TOOLS_DIR=str(checkout / TOOLS), YUKI_SOURCE_SNAPSHOT_SHA256=S["zip_sha256"],
                           YUKI_V4_PYTHON=python)
            prepend = list(spec.get("path_prepend", []))
            if spec.get("tooling_profile"):
                # The host's read-only Rust and MinGW installation; caches and targets stay in the controlled root.
                profile = json.loads(budget.expand(spec["tooling_profile"]).read_text(encoding="utf-8"))
                env.update(RUSTUP_HOME=profile["rustup_home"], YUKI_MINGW_BIN=profile["mingw_bin"])
                prepend += [str(Path(profile["cargo_home"]) / "bin"), profile["mingw_bin"]]
            if not sealed:
                env["PATH"] = os.pathsep.join(prepend + [env.get("PATH", "")])
            elif tools:  # in the run's directory, which K16 measures and the cleanup removes
                if not S.get("image_path"):
                    raise RuntimeError("the image names no PATH for the tools to go before")
                added = tool_env(tools, S["image_path"], {*env, *policy["required_env"]})  # before any download
                fetch_tools(tools, run / "tools", unit, room)
                env.update(added)
            problems = budget.check_env(env, policy, root, env_root)
            if problems:
                raise RuntimeError("; ".join(problems))
            memory = {name: controlled[name] for name in sealed["tmpfs"]} if sealed else {}
            for path in memory.values():
                if "," in path or ":" in path:
                    raise ValueError(f"docker cannot mount a tmpfs at {budget.portable(path)}")

            def container(command, workdir=checkout, card=True):
                """The docker run line for one command: removed when it ends, named and with the hostname
                the lease names before it starts, labelled with the slot so the slot's next holder finds it
                should it outlive this one, its own filesystem read-only, never pulling or logging to
                Docker's disk, the source and the tools read-only, and only the env root writable. Each bind
                mount has its path here, so every path the run names is the same on both sides; the tools
                also have TOOLS_AT. A card's container keeps sealed["tmpfs"] in memory; a fetch container
                writes the downloads to the env root."""
                name = "yuki-v41-" + S["card"].lower() + "-" + uuid.uuid4().hex
                lease.vouch(name)
                started.append(name)
                line = ["docker", "run", "--rm", "--init", "--read-only", "--pull=never", "--log-driver=none",
                        "--platform", sealed["platform"], "--memory", sealed["memory"], "--name", name,
                        "--hostname", name, "--label", f"{budget.SLOT_LABEL}={lease.slot}", "--workdir", str(workdir)]
                # A card's target, temporaries and cargo home are each a tmpfs, never the bind mount. Docker
                # Desktop's bind mount (fakeowner, over virtiofs) keeps only whole seconds of an mtime set in the
                # container, so cargo's dep-info stamps land before what a build script wrote that second and
                # every later cargo call rebuilds; it lets a second process take a lock the first holds, which
                # cargo's package and build locks and the cases' own locks rely on; and it refuses chmod on a
                # bound socket, which an owner makes (ci-arm64 evidence, f/virtiofs-mtime-evidence.txt and
                # f/bindmount-probe-all-paths.json). Exec, since tests and build scripts run from them; mode 1777
                # lets the image's user write them. Their bytes are memory, which budget.py contain answers for,
                # each mount apart, at each observation. A fetch container runs one cargo at a time, the only
                # one of the slot, so it writes the downloads to the bind mount, which a card's container mounts
                # read-only and its cargo home links to (budget.link_downloads()), so they are counted once.
                # What cargo fetch unpacks goes to a tmpfs (CARGO_SOURCES), so the bind mount keeps only the
                # downloads, which each card's cargo home unpacks again (budget.SEED_SKIPS).
                held = memory if card else {"CARGO_SOURCES": memory["CARGO_HOME"] + "/registry/src"}
                caps = dict(sealed["tmpfs"], CARGO_SOURCES=sealed["tmpfs"]["CARGO_HOME"])
                for path in dict.fromkeys(held.values()):
                    name = next(n for n, p in held.items() if p == path)
                    line += ["--tmpfs", f"{path}:rw,exec,nosuid,size={caps[name]},mode=1777"]
                if "CARGO_HOME" in held:
                    line += ["--mount", f"type=bind,source={held['CARGO_HOME']},target={budget.CARGO_SEED},readonly"]
                binds = [(env_root, True), (checkout, False), (cfg["lock"], False), (S["roots_path"], False),
                         (S["policy_path"], False)]
                # The source and the tools lie in the writable env root: each is mounted read-only at its own
                # path too, and Docker lays the deeper mount over the env root's.
                binds += [(run / "tools", False)] if tools else []
                for path, writable in binds:
                    if "," in str(path):
                        raise ValueError(f"docker cannot bind-mount {budget.portable(str(path))}")
                    line += ["--mount", f"type=bind,source={path},target={path}" + ("" if writable else ",readonly")]
                if tools:
                    line += ["--mount", f"type=bind,source={run / 'tools'},target={TOOLS_AT},readonly"]
                for key, value in sorted(env.items()):
                    line += ["--env", f"{key}={value}"]
                contain = [python, str(checkout / S["runner"] / "ci/v4/budget.py"), "contain", str(run / "observer")]
                for name, path in held.items():
                    contain += ["--tmpfs", f"{name}={path}"]
                contain += ["--downloads", f"CARGO_HOME={budget.CARGO_SEED}"] if "CARGO_HOME" in held else []
                return [*line, S["image"], *contain, "--", *command]

            # The switch may have emptied this platform's cargo downloads while another one built: what
            # the offline cache cannot give is fetched before the run, which then builds offline. Cargo
            # fetches in each lock's folder, where it takes the manifest beside the lock.
            cards = json.loads((checkout / "ci/checks.json").read_bytes())["cards"] if kind is REPOS["CORE"] else {}
            locks = ["Cargo.lock"] if S["mode"] == "suite" else prefetches(cards.get(S["card"], {}))
            if S["mode"] == "suite":
                # In Docker every card shares one container's tmpfs: the cards that build run one at a time.
                command = [python, "ci/suite.py", "--out", str(out)] + (["--one-builder"] if sealed else [])
            elif kind is not REPOS["CORE"]:
                command = card_command(S["card"], out, python)
            else:
                command = [python, "ci/check.py", S["card"], "--out", str(out)]
                command += ["--fault", S["fault"]] if S["fault"] else []
            if not sealed:
                for lock in locks:
                    budget.fetch_crates(checkout / Path(lock).parent, env)
                result["exit_code"] = budget.execute(command, cwd=checkout, env=env).returncode
            else:
                # A card in the container measures the host through this driver, which can see it: the stage
                # answers with an observation of its own (budget.stage(answer=...)).
                budget.make_real_dir(run / "observer")
                for lock in locks:  # each fetch, the offline one and any online one after it, a container of its own
                    folder = checkout / Path(lock).parent
                    try:
                        budget.fetch_crates(None, dict(os.environ), run=lambda line, **options: docked(
                            container(line, folder, card=False), **options))
                    except subprocess.CalledProcessError as error:  # the stage records its text
                        raise RuntimeError(f"{masked(error.cmd, lease.token)} exited {error.returncode}") from None
                result["exit_code"] = docked(container(command)).returncode
            if result["exit_code"]:
                raise RuntimeError(f"{S['card']} exited {result['exit_code']}")
            if S["host_candidate"]:
                pack = [sys.executable, "ci/host_candidate.py", "--manifest", str(out / "manifest.json"),
                        "--out", str(out / "handoff")]
                budget.execute(pack + (["--development"] if S["dirty"] else []), cwd=run, env=env, check=True)
            if S["release_candidate"]:
                budget.execute([sys.executable, "ci/candidate_job.py", "native", "--manifest", str(out / "manifest.json"),
                                "--out", str(out / "release-host")], cwd=run, env=env, check=True)

        def unreadable(error):
            raise error

        def pack():  # the run's own files only: a link is never followed, into a folder or to a file
            with zipfile.ZipFile(evidence["out"], "w", zipfile.ZIP_DEFLATED) as bundle:
                if not out.is_dir() or out.is_symlink() or os.path.isjunction(out):
                    return  # an output folder that is a link names files elsewhere: nothing is packed
                # A folder that cannot be read stops the packing, and with it the cleanup, so the run
                # keeps the only copy; a link or junction is pruned before the walk goes below it.
                for folder, folders, files in os.walk(out, followlinks=False, onerror=unreadable):
                    folders[:] = sorted(f for f in folders if not os.path.islink(os.path.join(folder, f))
                                        and not os.path.isjunction(os.path.join(folder, f)))
                    for name in sorted(files):
                        file = Path(folder) / name
                        if not file.is_symlink() and file.is_file():
                            bundle.write(file, file.relative_to(out))

        def stopped():
            """Return only once no container this run started can still write: Docker lists none of them after
            docker rm --force (budget.end_containers). Asked before anything here is packed or deleted. While the
            run holds the slot it ends every container of the slot; once a newer generation holds it, only the
            run's own, since the slot's others are that holder's, which ends what earlier ones left."""
            if started:
                budget.end_containers(lease.slot, None if lease.still_held() else started)
            running.clear()  # Docker lists none of them: no tmpfs is left to ask for

        def cleanup():
            stopped()
            if (out / "suite.json").is_file():  # the run directory goes; the record still names it
                result["suite_sha256"] = digest((out / "suite.json").read_bytes())
            pack()
            if run.exists():
                budget.inventory_remove(run)
            snapshot.unlink(missing_ok=True)
            budget.empty(env_root / policy["controlled_env"]["TMPDIR"])

        def save(record):  # also when Ctrl-C ends the stage
            if not evidence["out"].exists():  # the cleanup did not pack: it did not run, or stopped first
                held = lease.still_held()
                try:
                    stopped()
                except (budget.Busy, OSError, RuntimeError) as error:  # what is there stays in the run directory
                    record["problems"].append(f"evidence not packed: {error}; the run's files stay in {run}")
                    record["status"] = "fail"
                else:
                    if held:
                        pack()  # the stage deletes nothing more
                    else:  # the run's directories are the new holder's to read or empty
                        record["problems"].append(f"evidence not packed, since the build slot was lost: the run's "
                                                  f"files stay in {run}")
                        record["status"] = "fail"
            if incomplete:  # what a container held is unknown in part, or did not reach the H judgment
                record["problems"] += ["the K16 measurement is incomplete: " + why for why in dict.fromkeys(incomplete)]
                record["status"] = "fail"
            record["problems"] = [budget.public(problem, lease.token, S.get("workspace"))
                                  for problem in record["problems"]]
            summary = out / "suite.json"  # binds the record to this run for the merge gate
            if sealed:  # Docker's own disk, which K16's host total does not hold, and each container's memory
                peaks = {name: max([o.get("tmpfs", {}).get(name, 0) for o in record["observations"]], default=None)
                         for name in sealed["tmpfs"]}
                total = [o.get("tmpfs_bytes", 0) for o in record["observations"]]
                record["docker"] = dict(disk, image=S["image"], containers=started, after=docker_disk(sealed),
                                        memory=memory_left, tmpfs_peak_observed=max(total) if total else None,
                                        tmpfs_peaks_observed=peaks, memory_limit=sealed["memory"],
                                        memory_backed="each card container keeps " + ", ".join(sealed["tmpfs"])
                                                      + " in a tmpfs: tmpfs_bytes, the part of an observation's "
                                                      "bytes they held (tmpfs, each mount's), counts against H")
            if "precheck" in result:
                record["precheck"] = result["precheck"]
            record.update(recovery=lease.recovery, exit_code=result.get("exit_code"),
                          suite_sha256=digest(summary.read_bytes()) if summary.is_file() else result.get("suite_sha256"),
                          policy_sha256=S["policy_sha256"], roots_sha256=S["roots_sha256"],
                          validation=budget.validate(record, policy))
            evidence["k16"].write_bytes(json.dumps(record, indent=2).encode())

        record = budget.stage(S["platform"] + ":" + S["card"], stage, observe, policy, reclaim=lease.reclaim,
                              cleanup=cleanup, lease=lease, save=save, switch=lease.reclaim_inactive,
                              answer=run / "observer" if sealed else None, observing=recording.append)
    finally:
        lease.release()
    passed = (record["exit_code"] == 0 and record["status"] == "pass" and not record["validation"]
              and (S["mode"] != "suite" or bool(record.get("suite_sha256"))))
    print(MARK + json.dumps({"run_id": S["run_id"], "exit_code": record["exit_code"], "k16": record["status"],
                             "peak_observed": record["peak_observed"], "post_cleanup": record["post_cleanup"],
                             "evidence": {k: digest(p.read_bytes()) for k, p in evidence.items() if p.exists()}}),
          flush=True)
    return 0 if passed else 1


def cmd(*arguments):
    """One cmd.exe command line (the Windows OpenSSH shell) with every argument double-quoted."""
    for argument in arguments:
        if any(c in argument for c in '"%^&|<>\r\n'):
            raise ValueError("an argument cmd.exe cannot carry: " + argument)
    return " ".join('"' + argument + '"' for argument in arguments)


def windows_path(path):
    return str(path).replace("/", "\\")


def ssh(host, command, capture=False):
    # A Windows tool may print in the console's code page; the result line itself is ASCII JSON.
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, command],
                          capture_output=capture, text=True, encoding="utf-8", errors="replace")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("card", help="a registered card, or 'suite' for every card")
    parser.add_argument("--host", default="hjw")
    parser.add_argument("--linux", action="store_true", help="run in the host's WSL CI distribution")
    parser.add_argument("--linux-arm64", action="store_true", help="run in Docker on this Mac, as linux-aarch64")
    parser.add_argument("--host-candidate", action="store_true", help="also package the exact verified host or personal candidate")
    parser.add_argument("--release-candidate", action="store_true", help="package a clean verified CORE-039 release on HJW")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fault", choices=["swap", "empty"])
    parser.add_argument("--repo", type=Path, help="another repository's checkout, whose own card this is")
    args = parser.parse_args()
    out = args.out.resolve()
    kind = repository(args.card)
    foreign = kind is not None and kind is not REPOS["CORE"]
    if kind is None or foreign != (args.repo is not None):
        parser.exit(2, "a yuki-core card runs from this checkout, another repository's card from its --repo\n")
    repo = args.repo.resolve() if foreign else ROOT
    if foreign and (args.fault or args.host_candidate or args.release_candidate
                    or not re.fullmatch(r"[A-Z]+-[0-9]{3}", args.card) or not (repo / kind["wrapper"]).is_file()):
        parser.exit(2, "not a card of " + str(repo) + ": " + args.card + "\n")
    if not foreign and args.card != "suite" and args.card not in json.loads((ROOT / "ci/checks.json").read_bytes())["cards"]:
        parser.exit(2, "not a registered card: " + args.card + "\n")
    if args.release_candidate and (args.card != "CORE-039" or args.host_candidate):
        parser.error("release packaging requires CORE-039")
    if args.host_candidate and args.card not in HOST_CANDIDATES:
        parser.exit(2, "host candidate requires one of " + ", ".join(sorted(HOST_CANDIDATES)) + "\n")
    if args.linux_arm64 and (args.linux or args.host != "hjw" or args.host_candidate or args.release_candidate):
        parser.exit(2, "--linux-arm64 runs a card or the suite in Docker here, and nothing else\n")
    if args.linux_arm64 and not kind["wrapper"].endswith(".py"):
        parser.exit(2, f"{args.card} runs under Node, which the linux-arm64 image does not carry; "
                       "run it on macOS or hjw\n")
    if out.exists():
        parser.exit(2, "output exists; choose a new attempt\n")
    # Exactly these bytes go to the driver, which checks them against their digests and uses them.
    sent = {"roots": budget.roots_path().read_bytes(), "policy": budget.policy_path().read_bytes()}
    roots, policy = json.loads(sent["roots"]), json.loads(sent["policy"])
    host = "mac" if args.linux_arm64 else args.host
    platforms = roots["hosts"][host]["platforms"]  # remote paths stay text, never this machine's paths
    platform = "linux-aarch64" if args.linux_arm64 else "linux" if args.linux else "windows"
    spec = platforms[platform]
    if args.linux_arm64:  # the driver runs here, and reads what this side writes where it wrote it
        try:  # the run names the image by this ID, which the tag no longer moves
            image = accepted_image(spec["docker"], (ROOT / spec["docker"]["recipe"]).read_bytes())
        except ValueError as error:
            parser.exit(2, f"{budget.portable(str(error))}; python3 ci/v4/docker/image.py makes and accepts it\n")
        shared = here = budget.expand_text(spec["transfer"])
    else:
        shared = platforms["windows"]["transfer"]  # the transfer directory as SSH on Windows sees it
        here = spec["transfer"]  # and as the driver on the run's platform sees it
    if args.linux and not all(UNQUOTED.fullmatch(value) for value in (spec["wsl_distribution"], here)):
        parser.exit(2, "the WSL distribution and transfer path must be plain text wsl.exe takes unquoted\n")
    local = budget.host(roots, "mac", platform="macos")["controlled_root"] / "transfer"
    if args.linux_arm64 and Path(here) != local:
        parser.exit(2, "the linux-aarch64 platform's transfer directory must be this Mac's own\n")
    local.mkdir(parents=True, exist_ok=True)
    if foreign and os.path.lexists(repo / RESERVED[2]):  # another repository is read by git, never by its own record
        parser.exit(2, f"{repo} carries a source record of its own; run from a plain checkout\n")
    source = source_identity(repo)
    taken = [name for name in source["files"] if foreign and reserved(name)]
    if taken:
        parser.exit(2, f"{repo} uses the names the runner adds to its snapshot: {', '.join(taken)}\n")
    carried = {}
    if foreign:  # by the lock as the identity fixed it, before any file: a lock that does not hold refuses here
        try:
            lock = (repo / LOCK).read_bytes()
            if digest(lock) != source["files"].get(LOCK):
                raise ValueError(f"{LOCK} is not what the source identity fixed; start the run again")
            carried = core_tools(lock, CORE)
        except (OSError, ValueError) as error:
            parser.exit(2, f"the yuki-core files {repo} pins cannot be had: {error}\n")
    run_id = uuid.uuid4().hex
    launch = run_id + "-launch.sh"
    inputs = [run_id + ".zip", run_id + "-driver.py", run_id + "-roots.json", run_id + "-policy.json"]
    inputs += [launch] if args.linux else []
    # Every byte in this Mac's transfer directory counts in K16, whoever holds the slot. A run queued behind
    # another on this Mac puts no snapshot there: its driver runs from the runner's own files alone (DRIVER), and
    # once it holds the slot takes the checkout as the launch found it (take_checkout()). Its run is of the
    # runner's files as that checkout holds them.
    runner_zip = run_id + "-runner.zip"
    inputs += [runner_zip] if args.linux_arm64 else []
    runner = {name: (ROOT / name).read_bytes() for name in RUNNER_FILES}
    if args.linux_arm64 and not foreign and any(digest(data) != source["files"].get(name)
                                                for name, data in runner.items()):
        parser.exit(2, "the runner's files changed as the run started; start it again\n")
    outputs = [run_id + "-out.zip", run_id + "-k16.json"]
    report = None
    verified = published = False

    added = {**({RUNNER + name: data for name, data in runner.items()} if foreign else {}),
             **{TOOLS + "/" + name: data for name, data in carried.items()}}

    def pack():  # the snapshot; returns its digest
        with zipfile.ZipFile(local / inputs[0], "w", zipfile.ZIP_DEFLATED) as bundle:
            for name in source["files"]:
                bundle.write(repo / name, name)
            bundle.writestr(".yuki-source.json", json.dumps(source, ensure_ascii=False))
            for name, data in added.items():
                bundle.writestr(name, data)
        return digest((local / inputs[0]).read_bytes())

    try:
        for name in sent:
            (local / f"{run_id}-{name}.json").write_bytes(sent[name])
        if args.linux_arm64:
            with zipfile.ZipFile(local / runner_zip, "w", zipfile.ZIP_DEFLATED) as bundle:
                for name, data in runner.items():
                    bundle.writestr((RUNNER if foreign else "") + name, data)
        announced = snapshot_sha256(dict(source["files"], **{name: digest(data) for name, data in added.items()}))
        values = {"run_id": run_id, "zip_sha256": announced if args.linux_arm64 else pack(), "host": host,
                  "platform": platform, "snapshot": here + "/" + inputs[0], "mode": "suite" if args.card == "suite" else "card",
                  "card": args.card, "fault": args.fault, "host_candidate": args.host_candidate,
                  "release_candidate": args.release_candidate, "dirty": source["dirty"],
                  "runner": RUNNER if foreign else "",
                  **{f"{name}_path": f"{here}/{run_id}-{name}.json" for name in sent},
                  **{f"{name}_sha256": digest(data) for name, data in sent.items()}}
        if args.linux_arm64:  # with the image's own PATH, which a card's tools go before
            configured = dict(e.partition("=")[::2] for e in (image.get("Config") or {}).get("Env") or [])
            # The length of each file take_checkout() writes, which the driver's precheck counts before it writes any.
            sizes = dict({name: os.lstat(repo / name).st_size for name in source["files"]},
                         **{name: len(data) for name, data in added.items()})
            values.update(image=image["Id"], image_path=configured.get("PATH"), workspace=str(budget.inventory.workspace()),
                          source=source, repo=str(repo), core=str(CORE), runner_zip=here + "/" + runner_zip,
                          runner_sha256=digest((local / runner_zip).read_bytes()), sizes=sizes)
        (local / inputs[1]).write_text("SETTINGS = " + repr(json.dumps(values)) + "\n" + DRIVER, encoding="utf-8")
        if args.linux:
            # systemd needs a moment after the distribution boots, and systemd-run --wait --pipe needs
            # systemd itself on the system bus, which comes up after systemd answers on its private
            # socket; without it nothing is dispatched. Thirty probes of at most two seconds, two
            # seconds apart, bound the wait to two minutes without reading a clock WSL may step. The
            # driver runs as the CI user under a memory
            # ceiling so the shared WSL VM keeps room for the other distributions, and is the kernel's
            # first victim should the VM itself run short. An OOM kill ends only its victim: under the
            # default OOMPolicy=stop it ended the driver too, which then left no evidence and never
            # released the slot.
            (local / launch).write_text(
                "ready=; for i in $(seq 30); do busctl --system --timeout=2 call org.freedesktop.systemd1 "
                "/org/freedesktop/systemd1 org.freedesktop.DBus.Peer Ping >/dev/null 2>&1 && ready=1 && break; "
                "sleep 2; done\n"
                '[ -n "$ready" ] || { echo "systemd never answered on the system bus" >&2; exit 75; }\n'
                f"exec systemd-run --quiet --wait --collect --pipe -p MemoryMax={shlex.quote(spec['memory_max'])} "
                "-p OOMPolicy=continue -p OOMScoreAdjust=1000 "
                f"-p User={shlex.quote(spec['wsl_user'])} python3.12 {shlex.quote(here + '/' + inputs[1])}\n",
                encoding="utf-8", newline="\n")
        if args.linux_arm64:  # the driver runs here, where Docker runs its containers
            ran = subprocess.run([sys.executable, str(local / inputs[1])], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace")
        else:
            ssh(args.host, "if not exist " + cmd(windows_path(shared)) + " mkdir " + cmd(windows_path(shared)))
            subprocess.run(["scp", "-q", *[str(local / name) for name in inputs], args.host + ":" + shared + "/"],
                           check=True)
            if args.linux:
                command = " ".join([cmd(spec["wsl_exe"]), "--distribution", spec["wsl_distribution"], "--user",
                                    "root", "--exec", "/bin/sh", here + "/" + launch])
            else:
                command = cmd("python", windows_path(shared + "/" + inputs[1]))
            ran = ssh(args.host, command, capture=True)
        print(ran.stdout or "", end="", flush=True)
        print(ran.stderr or "", end="", file=sys.stderr, flush=True)
        marked = [line for line in (ran.stdout or "").splitlines() if line.startswith(MARK)]
        report = json.loads(marked[-1][len(MARK):]) if marked else None
        report = report if isinstance(report, dict) and report.get("run_id") == run_id else None
        if not args.linux_arm64:
            subprocess.run(["scp", "-q", *[args.host + ":" + shared + "/" + name for name in outputs], str(local) + "/"],
                           check=False)
        fetched = {"out": local / outputs[0], "k16": local / outputs[1]}
        verified = report is not None and all(
            path.is_file() and digest(path.read_bytes()) == report["evidence"].get(name) for name, path in fetched.items())
        remote = [shared + "/" + name for name in outputs]
        if not verified and args.linux_arm64:  # the driver wrote here: these are the only copies
            print(json.dumps({"status": "failed", "failure": "evidence not verified; kept here",
                              "local_evidence": [str(p) for p in fetched.values() if p.exists()]}))
            return 1
        if not verified:
            print(json.dumps({"status": "failed", "failure": "evidence not fetched and verified; kept on the host",
                              "remote_evidence": remote}))
            return 1
        # The output appears whole or not at all, and only then does the host's copy go.
        partial = out.parent / f".{out.name}.{run_id}.partial"
        try:
            partial.mkdir(parents=True)
            with zipfile.ZipFile(fetched["out"]) as bundle:
                for member in bundle.infolist():
                    if not (partial / member.filename).resolve().is_relative_to(partial.resolve()):
                        raise ValueError("artifact path escapes output")
                bundle.extractall(partial)
            (partial / "k16-stage.json").write_bytes(fetched["k16"].read_bytes())
            os.rename(partial, out)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            if partial.exists():
                shutil.rmtree(partial, ignore_errors=True)
            print(json.dumps({"status": "failed", "failure": "verified evidence could not be published: " + str(error),
                              "local_evidence": [str(p) for p in fetched.values()], "remote_evidence": remote}))
            return 1
        published = True
        record = json.loads(fetched["k16"].read_bytes())
        if not args.linux_arm64:
            ssh(args.host, "del /q " + cmd(*[windows_path(name) for name in remote]))
    finally:
        if not args.linux_arm64:
            ssh(args.host, "del /q " + cmd(*[windows_path(shared + "/" + name) for name in inputs]) + " 2>nul & exit 0")
        # A verified archive that could not be published here stays, as its remote copy does. On this
        # Mac's linux-aarch64 platform the driver wrote here, and its evidence goes only once published.
        for name in inputs + (outputs if published or not (verified or args.linux_arm64) else []):
            (local / name).unlink(missing_ok=True)
    summary = out / ("suite.json" if args.card == "suite" else "manifest.json")
    summary = json.loads(summary.read_text(encoding="utf-8")) if summary.exists() else {}
    status = ("verified" if summary.get("verified") else "failed") if args.card == "suite" else summary.get("status", "failed")
    problems = budget.validate(record, policy)
    if record.get("stage") != platform + ":" + args.card:
        problems.append(f"the K16 record is of stage {record.get('stage')}, not {platform}:{args.card}")
    if kind["binds"] and not kind["binds"](args.card, values["zip_sha256"], summary):
        status = "not this run's: " + str(status)  # another card's, another phase's or another snapshot's
    missing = undelivered(out, summary.get(kind["declares"])) if args.card != "suite" else []
    if missing:
        status = "evidence it declares did not arrive whole: " + ", ".join(missing)
    passed = (status == ("verified" if args.card == "suite" else kind["passes"]) and record["status"] == "pass"
              and not problems and report.get("exit_code") == 0)
    print(json.dumps({"out": str(out), "platform": platform, "status": status if passed else "failed",
                      "card_status": status, "k16": record["status"], "k16_problems": record["problems"] + problems,
                      "peak_observed": record["peak_observed"], "source_commit": source["commit"],
                      "source_tree": source["tree_sha256"]}))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
