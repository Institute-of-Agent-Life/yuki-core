"""Apply an approved CORE-059 cleanup plan, one rechecked action at a time.

python ci/v4/clean.py plan --out PLAN [--accept-gaps FILE]          # inventory this host, a dry run
python ci/v4/clean.py decide PLAN --reviews REVIEWS --out DECIDED   # turn reviewed units into actions
python ci/v4/clean.py apply DECIDED --approve SHA256 [--apply] [--report OUT]

The plan's exact bytes must hash to --approve. Without --apply nothing changes. Each run first
reads again what no action may touch: protected and toolchain roots, the archive, the quarantine,
and each repository's current latest candidate index and packages; a repository whose latest cannot
be read stands whole. An action is refused outside the host's repositories and controlled root, in
or around one of those, on a link, on another volume than the controlled root, whose quarantine it
must pass through, or when its decision does not fit its unit. It is skipped when
its identity cannot be read, when its fingerprint, worktree status or open files changed since
planning, or when the open-file probe meets a process it cannot inspect that the plan did not accept.
--accept-gaps names those processes ({"identities": [[uid, executable], ...], "reason": ...}); a
process whose executable cannot be read is never accepted. An accepted process is trusted by
identity alone: a file it holds open is deleted anyway, and whatever it writes there afterwards is
lost when it closes the file. The operator accepts that risk. On Linux the probe can read, and with
/proc's hidepid even see, other users' processes only as root, so there --apply runs only as root.
Receipts and files that are not known build output are copied into the archive's directory for
this plan, archive/<plan digest prefix>/, each file verified (a receipt against the digest the plan
recorded), and published only once the unit still matches its plan; nothing there is overwritten.
A directory moves into its own slot of <controlled root>/quarantine before it is deleted and moves
back when it changed. A file, or each member of a group, moves into its unit's slot too, once it is
the file the plan measured, and goes only when what reached the slot is that file with the same bytes;
else every member moves back, so a file saved under the old name meanwhile is a new one and stays.
Moving back never replaces what took the name meanwhile: what cannot move back stays in quarantine and
is reported. Within one run, removing a name of a file with several names changes the change time
and link count of the others; a later action holding one accepts exactly that change. A checkout is
rechecked (lock, HEAD, status, index flags that hide edits, integration) right before it goes. A
worktree is archived through git's plumbing under refs/archive/v41/<plan digest prefix>/<action index>,
its staged and its working content both, with no hook run and its HEAD, index and files untouched; a
worktree holding another repository, a subtree nobody can read or edits an index flag hides is never
archived. Git then drops its record through `git worktree remove`, never forced. A worktree's HEAD must
be the one its plan approved, never one read during the run; one that goes without an archive must also
have nothing staged and its HEAD inside one of the plan's integration refs. Both hold when its index is
copied and again right before git drops it, with the tree already in quarantine, when its HEAD, index
file and the tree that index holds must also still be what was recorded when the index was copied; else
the tree moves back. Git has no lock that holds across its removal, so right before it the worktree's
own git directory, .git/worktrees/<name>, is copied into the run's archive under
.worktree-records/<action index>/<attempt>: whatever git writes there between that check and its own
removal of the worktree's record can be recovered from that copy.
"""

import argparse
import collections
import contextlib
import errno
import functools
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True  # the modules below are imported from the checkout, which stays as it is
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import budget  # noqa: E402
import inventory  # noqa: E402

DELETING = {"delete", "extract-preserved-then-delete", "extract-unrecognized-then-delete", "extract-all-then-delete"}
# The actions that may reclaim each kind of unit; a unit of any other kind is only ever kept. A worktree
# goes only through git, and a clone's own files are archived whole or not at all.
ACTIONS = {"worktree": {"git worktree remove", "extract-preserved-then-git worktree remove",
                        "archive-worktree-then-remove"},
           "clone": {"delete", "extract-preserved-then-delete", "extract-all-then-delete"},
           **{kind: DELETING for kind in ("cache", "artifacts", "target", "build-output", "ci-run", "ci-transfer-zip",
                                          "appledouble", "unknown", "untracked")}}
RECLAIM = set().union(*ACTIONS.values())
# The actions that do not extract a unit's preserved receipts first.
PLAIN = {"delete", "git worktree remove"}
# A unit kept for one of these is never released by a review.
FINAL_KEEP = {"inside_protected", "holds_protected", "in_use", "locked", "open_probe_incomplete"}
FINAL_KINDS = {"protected", "toolchain", "git-metadata", "source"}
DECISIONS = {"extract-unrecognized-then-delete", "archive-worktree-then-remove", "extract-all-then-delete",
             "delete", "keep"}
# What a worktree archive cannot keep: a repository anywhere below the tree, whose commits git add never
# records, a subtree git or the walk cannot read, and edits an index flag hides, which git add skips as
# git status does. A worktree holding one is never archived.
ARCHIVE_STOPS = {"nested_checkout", "unreadable", "hidden_changes"}


class Refused(Exception):
    """The plan or an action may not be applied."""


class Skipped(Exception):
    """The action stops and leaves its target as it was: the target changed, or git refused."""


def sha256(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def path_bytes(entry):
    """The exact name an action or review refers to, its parents resolved; two names that print
    alike stay apart."""
    return os.fsencode(inventory.norm(Path(exact(entry["path"], entry.get("path_hex")))))


def unfit(action):
    """Why an action's decision does not fit its unit, or None."""
    if action["action"] not in ACTIONS.get(action["kind"], ()):
        return f"{action['action']} does not apply to a unit of kind {action['kind']}"
    if action["action"] in PLAIN and any(r["state"] != "missing" for r in action["preserve"]):
        return "the plan preserves receipts in this unit; only a decision that extracts them may remove it"
    return None


PLACEHOLDERS = ("{workspace}", "{home}")
OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")  # a SHA-1 or SHA-256 commit id


def native(plan):
    """Refused unless plan names this host's paths as they are: the plan CORE-059 publishes is evidence,
    marked evidence_only, and names paths through placeholders, in a path's hex as well."""
    if "evidence_only" in plan:  # the mark refuses whatever its value
        raise Refused("this plan is CORE-059's published evidence, not a plan to apply; "
                      "decide and apply the native plan `clean.py plan` writes")

    def held(value, key=""):
        if isinstance(value, dict):
            return any(held(k) or held(v, k) for k, v in value.items())
        if isinstance(value, list):
            return any(held(item, key) for item in value)
        if isinstance(value, str) and key == "path_hex":
            try:
                value = bytes.fromhex(value).decode("utf-8", "surrogateescape")
            except ValueError:
                return False  # the format check names a malformed hex
        return isinstance(value, str) and any(p in value for p in PLACEHOLDERS)
    if held(plan):
        raise Refused("the plan names paths through " + " or ".join(PLACEHOLDERS) + ", as published evidence "
                      "does; decide and apply the native plan `clean.py plan` writes")


def plan_format(plan):
    """The first field where plan departs from the format decide and apply read, or None."""
    def text(value):
        return isinstance(value, str) and value != ""

    def count(value):
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    def hexed(value):
        try:
            return isinstance(value, str) and bytes.fromhex(value) != b""
        except ValueError:
            return False

    def strings(value):
        return isinstance(value, list) and all(map(text, value))

    def receipt(record):
        return (isinstance(record, dict) and all(text(record.get(k)) for k in ("repo", "path", "source", "state"))
                and (record.get("sha256") is None or isinstance(record["sha256"], str)
                     and inventory.HEX64.fullmatch(record["sha256"]) is not None)
                and (record.get("bytes") is None or count(record["bytes"])))

    def identity(value):
        return value is None or isinstance(value, str) and inventory.HEX64.fullmatch(value) is not None

    def measured(value):
        return isinstance(value, dict) and identity(value.get("identity")) and all(
            count(value[key]) for key in ("files", "logical_bytes", "newest_mtime_ns") if key in value)

    def checkout(value):  # what a worktree's or clone's recheck reads
        return value is None or isinstance(value, dict) and (value.get("repo") is None or text(value["repo"])) \
            and (value.get("head") is None or isinstance(value["head"], str)
                 and OBJECT_ID.fullmatch(value["head"]) is not None) \
            and (value.get("integration_refs") is None or strings(value["integration_refs"]))
    if plan.get("dry_run") is not True or plan.get("format") != 2:
        return "format and dry_run: not a CORE-059 dry-run plan of format 2"
    probe = plan.get("open_probe", {})
    accepted = probe.get("accepted_gaps") if isinstance(probe, dict) else None
    if not isinstance(probe, dict) or accepted is not None and not (
            isinstance(accepted, dict) and isinstance(accepted.get("identities", []), list)
            and all(isinstance(i, list) and len(i) == 2 for i in accepted.get("identities", []))):
        return "open_probe"
    if "totals" in plan and not (isinstance(plan["totals"], dict) and count(plan["totals"].get("all"))):
        return "totals"
    if not isinstance(plan.get("actions"), list):
        return "actions"
    for index, action in enumerate(plan["actions"]):
        if not isinstance(action, dict):
            return f"actions[{index}]"
        members = action.get("members")
        fields = {
            "path": text(action.get("path")), "kind": text(action.get("kind")),
            "action": action.get("action") in RECLAIM | {"keep", "review"},
            "bytes": count(action.get("bytes")), "reasons": strings(action.get("reasons")),
            "preserve": isinstance(action.get("preserve"), list) and all(map(receipt, action["preserve"])),
            "fingerprint": measured(action.get("fingerprint")),
            "path_hex": "path_hex" not in action or hexed(action["path_hex"]),
            "members": members is None or strings(members) and members != [],
            "members_hex": "members_hex" not in action or isinstance(members, list)
                           and isinstance(action["members_hex"], list) and len(action["members_hex"]) == len(members)
                           and all(h is None or hexed(h) for h in action["members_hex"]),
            "unshared_bytes": "unshared_bytes" not in action or count(action["unshared_bytes"]),
            "shared": "shared" not in action or isinstance(action["shared"], list) and all(
                isinstance(s, list) and len(s) == 5 and all(map(count, s)) for s in action["shared"]),
            "git": checkout(action.get("git")),
            "review": "review" not in action or isinstance(action["review"], dict),
        }
        wrong = [name for name, fits in fields.items() if not fits]
        if wrong:
            return f"actions[{index}].{wrong[0]}"
    return None


def load_plan(plan_path, approve=None):
    """The plan at plan_path, read and checked whole before anything with a side effect: the approved
    one when approve is given, in the format decide and apply read, and native to this host."""
    data = Path(plan_path).read_bytes()
    if approve is not None and hashlib.sha256(data).hexdigest() != approve:
        raise Refused("the plan's digest is not the approved one")
    try:
        plan = json.loads(data)
    except ValueError as error:
        raise Refused(f"the plan is not JSON: {error}")
    if not isinstance(plan, dict):
        raise Refused("the plan is not a JSON object")
    native(plan)  # first, so published evidence is named as such
    wrong = plan_format(plan)
    if wrong:
        raise Refused("the plan is not in the format clean.py reads, at " + wrong)
    return plan


class Checked(dict):
    """A plan ready() read and checked whole, with the digest it was approved under."""

    def __init__(self, plan, approve):
        super().__init__(plan)
        self.approve = approve


def ready(plan_path, approve, apply, probe=None):
    """The approved plan, refused before anything with a side effect unless approve names its digest, it
    passes load_plan's checks and, to apply on Linux, the run is root's."""
    if not isinstance(approve, str) or inventory.HEX64.fullmatch(approve) is None:
        raise Refused("apply needs --approve with the SHA-256 of the plan's exact bytes")
    plan = Checked(load_plan(plan_path, approve), approve)
    rooted(apply, probe)
    return plan


def rooted(apply, probe):
    """Refused when the run would apply on Linux without root, where only root sees every process."""
    if apply and probe is None and sys.platform.startswith("linux") and os.geteuid() != 0:
        raise Refused("on Linux only root sees every process that may hold a file open; apply as root")


def decide(plan_path, reviews_path, out_path):
    """Write a new plan where each reviewed unit carries the operator's decision and reason."""
    plan = load_plan(plan_path)
    reviews = {}
    for review in json.loads(Path(reviews_path).read_text(encoding="utf-8")):
        if review["decision"] not in DECISIONS or not review.get("reason"):
            raise Refused("a review needs a known decision and a reason: " + review["path"])
        reviews[path_bytes(review)] = review
    seen = set()
    for action in plan["actions"]:
        key = path_bytes(action)
        review = reviews.get(key)
        if review and review["decision"] != "keep" and (
                action["kind"] in FINAL_KINDS or FINAL_KEEP & set(action["reasons"])):
            raise Refused("a review cannot release a unit kept as " +
                          ", ".join(sorted(FINAL_KEEP & set(action["reasons"])) or [action["kind"]]) + ": " +
                          action["path"])
        misfit = review and review["decision"] != "keep" and unfit({**action, "action": review["decision"]})
        if misfit:
            raise Refused(misfit + ": " + action["path"])
        stops = review and review["decision"] == "archive-worktree-then-remove" and ARCHIVE_STOPS & set(action["reasons"])
        if stops:
            raise Refused("the archive cannot keep a worktree it plans as " + ", ".join(sorted(stops)) + ": " +
                          action["path"])
        if review:
            seen.add(key)
            action["review"] = {"decision": review["decision"], "reason": review["reason"], "was": action["action"]}
            action["action"] = review["decision"]
    unknown = set(reviews) - seen
    if unknown:
        raise Refused("reviews name paths the plan does not: " +
                      ", ".join(sorted(os.fsdecode(k).encode("utf-8", "backslashreplace").decode() for k in unknown)))
    plan["reviewed"] = True
    plan["blockers"] = [a for a in plan["actions"] if a["action"] == "review"]
    plan["projected_freed_bytes"], plan["projected_after_bytes"] = projection(plan)
    Path(out_path).write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# The actions that archive what the plan does not size: at most their whole unit stays on the host.
WHOLE = {"extract-all-then-delete", "extract-unrecognized-then-delete", "archive-worktree-then-remove"}


def projection(plan):
    """(bytes freed, host total after) once the plan's final actions run: a file with several names is
    freed when its last name goes, and the total after still holds every copy they keep, each preserved
    receipt once and, for an action that archives what the plan does not size, its whole unit. An
    archive copies each name of a file with several names into a file of its own, so a unit's copy
    counts each name it archives, apart from the bytes its delete frees."""
    going = [a for a in plan["actions"] if a["action"] in RECLAIM]
    released = sum(freed(going))
    whole = sum(a.get("unshared_bytes", a["bytes"]) + sum(size * names for _, _, size, names, _ in a.get("shared", ()))
                for a in going if a["action"] in WHOLE)
    records = {(r["repo"], r["path"]): r.get("bytes") or 0 for a in going
               if a["action"] not in PLAIN | WHOLE for r in a["preserve"]}
    receipts = sum(size for (repo, path), size in records.items()  # one inside a kept directory is in its bytes
                   if not any(other_repo == repo and path.startswith(other + "/") for other_repo, other in records))
    total = (plan.get("totals") or {}).get("all")  # a plan without totals projects no total
    return released, None if total is None else total - released + whole + receipts


def freed(actions):
    """Bytes each action frees when all of them are deleted in this order: its files with one name, and
    a file with several names once its last name goes. A name no action deletes keeps its file."""
    names, result = {}, []
    for action in actions:
        total = action.get("unshared_bytes", action["bytes"])
        for dev, ino, size, count, nlink in action.get("shared", ()):
            before = names.get((dev, ino), 0)
            names[(dev, ino)] = before + count
            if before < nlink <= before + count:
                total += size
        result.append(total)
    return result


def owner(path, host):
    """(repository root, name) holding path, or the controlled root."""
    candidates = [(Path(r), Path(r).name) for r in host["repos"].values()]
    candidates.append((Path(host["controlled_root"]), "controlled-root"))
    for base, name in sorted(candidates, key=lambda c: -len(inventory.norm(c[0]).parts)):
        base_n = inventory.norm(base)
        if base_n in path.parents:
            return base_n, name
    return None, None


def standing_roots(host):
    """What no action of this run may touch, whatever its plan says, read when the run starts:
    protected and toolchain roots, the archive and the quarantine, and each repository's latest
    candidate index and packages as its progress document names them now. A repository whose latest candidate
    cannot be read, or whose .git is missing, stands whole. [(path, what it is)]"""
    roots = [(p, "a protected root") for p in host["protected"]]
    roots += [(p, "a toolchain root") for p in host.get("toolchains", ())]
    roots += [(host["archive"], "the archive"), (Path(host["controlled_root"]) / "quarantine", "the quarantine")]
    for repo in host["repos"].values():
        for root in inventory.repo_root(repo):
            if root.get("receipts_failed"):
                roots.append((repo, "a repository whose latest candidate cannot be read"))
            elif root["kind"] == "protected":
                roots.append((root["path"], root["reason"] if root["reason"] == inventory.REPO_UNREADABLE
                              else "the latest candidate"))
    return [(inventory.norm(Path(p)), Path(p).resolve(), what) for p, what in roots]


def refusal(action, host, targets, standing):
    """Why an action may not touch its targets, or None. A target is compared with each standing root
    by name and by real path, links followed for the comparison only, so a root named through a link
    still covers what lies at its real path."""
    for target in targets:
        base, _ = owner(target, host)
        if base is None:
            return "outside the host's repositories and controlled root"
        for root, real, what in standing:
            if any(one == other or other in one.parents or one in other.parents
                   for one in (target, target.resolve()) for other in (root, real)):
                return "inside or around " + what
        if inventory.is_link(target):
            return "a link; links are never deleted by a plan"
        if os.path.lexists(target) and os.lstat(target).st_dev != volume(host["controlled_root"]):
            return ("on another volume than the controlled root, whose quarantine everything passes "
                    "through before it is deleted")
    return None


def volume(path):
    """The device of path, or of its nearest parent that exists: where it is, or would be made."""
    path = Path(path).absolute()
    return os.stat(next(p for p in (path, *path.parents) if os.path.exists(p))).st_dev


def made(path):
    """budget.make_real_dir(path), refused the cleaner's way: a directory reached without links, made
    where it is missing, so nothing a cleanup creates lands where a link points."""
    try:
        return budget.make_real_dir(path)
    except OSError as error:
        raise Refused(str(error))


def quarantine_slot(host, slot, target):
    """A unit's own slot of the controlled root's quarantine, on target's volume, made if missing and
    empty: one an earlier attempt left holding something waits for review."""
    root = made(Path(host["controlled_root"]) / "quarantine")
    if os.lstat(root).st_dev != os.lstat(target).st_dev:
        raise Refused("the quarantine is on another volume than " + str(target))
    room = made(root / slot)
    if os.listdir(room):
        raise Refused("an earlier attempt left this unit in quarantine; review it first: " + str(room))
    return room


def quarantine(target, host, slot):
    """Move a directory about to be deleted into its own slot of the controlled root's quarantine, on
    the same volume, so a writer that names it afterwards makes a new tree instead of adding to the one
    going. Its fingerprint does not count the moved directory's own times. Returns its new place."""
    room = quarantine_slot(host, slot, target)
    place = room / target.name
    try:
        os.rename(target, place)
    except OSError:
        room.rmdir()
        raise
    return place


def claim(targets, planned, host, slot, touched, claimed, pinned):
    """Move a file action's files, a single file or a group's members, into the unit's quarantine slot,
    on the same volume, so a writer that names one afterwards makes a new file instead of losing it.

    On POSIX each file is first held open, its handle added to pinned for the caller to close: lstat must
    show a regular file before the open, and the handle must hold one after it, closed unread otherwise.
    A FIFO that takes the name in the instant between the two is opened and closed at once; that window
    stays, as reading a file's bytes before the move needs a handle on it, and a write in place right
    before the move is otherwise lost.

    Then each must be the regular file the plan measured: their identities, as lstat shows them and as
    touched lets the run's own removals stand, sum to the plan's, before and after each one's bytes are
    read, through its handle where one is held. Each file then moves and is appended to claimed. In the
    slot each must be the file that left and hold the same bytes (unchanged); its change time after the
    move and its digest stay in its Claimed record for the caller to compare again before it goes.
    Anything else raises Skipped, and the caller moves back what claimed holds."""
    handles = [None] * len(targets)
    if os.name != "nt":  # Windows cannot rename a file held open by a handle Python opens
        room_for_handles(len(pinned) + len(targets))
        for index, target in enumerate(targets):
            try:
                if not stat.S_ISREG(os.lstat(target).st_mode):
                    raise Skipped(f"no longer a regular file: {target}")
                handles[index] = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                raise Skipped(f"gone since the last check: {target}")
            except OSError as error:
                raise Skipped(f"cannot be held open: {target}: {error.strerror or error}")
            pinned.append(handles[index])
            if not stat.S_ISREG(os.fstat(handles[index]).st_mode):
                raise Skipped(f"no longer a regular file: {target}")

    def marks():
        found = []
        for target, handle in zip(targets, handles):
            try:
                info = os.lstat(target)
            except FileNotFoundError:
                raise Skipped(f"gone since the last check: {target}")
            if not stat.S_ISREG(info.st_mode):
                raise Skipped(f"no longer a regular file: {target}")
            if handle is not None and not same_file(info, os.fstat(handle)):
                raise Skipped(f"another file than the one held open: {target}")
            found.append((info, inventory.identity(target.name, info, target,
                                                   ctime=inventory.planned_change(info, touched))))
        return found
    before = marks()
    known = [mark for _, mark in before]
    if None in known or format(sum(known) % inventory.IDENTITY_MOD, "064x") != planned["identity"]:
        raise Skipped("changed since the last check")
    digests = [claimed_digest(target, handle) for target, handle in zip(targets, handles)]
    if None in digests or [mark for _, mark in marks()] != known:
        raise Skipped("changed while its bytes were read")
    for (info, _), digest in zip(before, digests):  # accepted as this run's own change: its bytes must be too
        noted = (touched or {}).get((info.st_dev, info.st_ino))
        if inventory.planned_change(info, touched) is not None and noted[3:4] != (digest,):
            raise Skipped("its bytes changed after this run removed another name of its file")
    room = quarantine_slot(host, slot, targets[0])
    for target, (info, _), handle in zip(targets, before, handles):
        os.rename(target, room / target.name)
        claimed.append(Claimed(room / target.name, target, info, handle))
    for index, item in enumerate(claimed):
        shown = os.fstat(item.handle) if item.handle is not None else os.lstat(item.place)
        try:
            held = attributes(item.place, item.handle)
        except OSError as error:
            raise Skipped(f"its extended attributes cannot be read in quarantine: {item.target}: {error}")
        claimed[index] = item = item._replace(changed=shown.st_ctime_ns, digest=digests[index], attributes=held)
        if not unchanged(item):
            raise Skipped(f"what moved into quarantine from {item.target} is another file or holds other bytes")


class Claimed(collections.namedtuple("Claimed", "place target info handle changed digest attributes",
                                     defaults=(None, None, None, None))):
    """A file claim() moved: where it is, where it was, its lstat before the move, and once checked in
    the slot its handle (None on Windows), its change time after the move, its digest and its extended
    attributes (attributes())."""


def attributes(place, handle):
    """A claimed file's extended attributes, each name with its value, read through its handle where one is
    held; None where os lists none (macOS, Windows). A new attribute moves the change time, but Linux's tmpfs
    moves it only at the kernel's clock tick, so a writer's attribute may leave the change time the claim saw.
    A filesystem that keeps none shows none."""
    if not hasattr(os, "listxattr"):
        return None
    try:
        if handle is not None:
            return {name: os.getxattr(handle, name) for name in sorted(os.listxattr(handle))}
        return {name: os.getxattr(place, name, follow_symlinks=False)
                for name in sorted(os.listxattr(place, follow_symlinks=False))}
    except OSError as error:
        if error.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            return {}
        raise


def claimed_digest(place, handle):
    """The SHA-256 of a claimed file's bytes, read through its handle where one is held, or None."""
    if handle is None:
        return inventory.read_receipt(place)[0]
    digest, offset = hashlib.sha256(), 0
    while chunk := os.pread(handle, 1 << 20, offset):
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest()


def room_for_handles(count):
    """Raise this process's soft limit on open files so a group's members can all be held at once, as far
    as the hard limit allows; an open past it fails, and the action is skipped."""
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = count + 256  # the run's own files besides
    if soft != resource.RLIM_INFINITY and want > soft:
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_NOFILE, (want if hard == resource.RLIM_INFINITY else min(want, hard), hard))


def same_file(now, before):
    """now shows the regular file before showed, unwritten: the same device, inode, size and mtime."""
    return stat.S_ISREG(now.st_mode) and (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) == \
        (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)


def unchanged(item, reread=True):
    """The claimed file is as claim() checked it: its name and its handle show the one regular file the
    handle holds, or on Windows, where none is held, the name shows the device and inode of the file that
    left, which NTFS keeps across a rename; macOS's exFAT may give an empty file another made-up inode
    number at the rename, and its name and handle then show the same one. Both show the size and mtime it
    left with and the change time it had in the slot, which a write, a restored mtime or a new extended
    attribute moves; where os lists them, the extended attributes it had in the slot, since a change time may
    not move within a clock tick; and with reread its bytes still have the digest read before the move."""
    now = os.lstat(item.place)
    held = os.fstat(item.handle) if item.handle is not None else now
    anchor = held if item.handle is not None else item.info
    if not (stat.S_ISREG(now.st_mode) and stat.S_ISREG(held.st_mode)) or \
            (now.st_dev, now.st_ino) != (anchor.st_dev, anchor.st_ino) or \
            any((seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns) !=
                (item.info.st_size, item.info.st_mtime_ns, item.changed) for seen in (now, held)):
        return False
    if item.attributes is not None:
        try:
            if attributes(item.place, item.handle) != item.attributes:
                return False
        except OSError:
            return False
    return not reread or claimed_digest(item.place, item.handle) == item.digest


def restore(place, target):
    """Move a quarantined tree back where it was, never over whatever took that name meanwhile."""
    rename_new(place, target)
    with contextlib.suppress(OSError):
        place.parent.rmdir()  # an empty slot is reused


def release(claimed):
    """Move claimed files back where they were, never over whatever took a name meanwhile: such a file
    stays in quarantine, and Refused names it."""
    stuck = []
    for place, target, *_ in reversed(claimed):
        try:
            rename_new(place, target)
        except OSError as error:
            stuck.append(f"{place.name}: {error}")
    if stuck:
        raise Refused("; ".join(stuck))
    with contextlib.suppress(OSError):
        claimed[0][0].parent.rmdir()


@functools.cache
def libc():
    import ctypes
    return ctypes.CDLL(None, use_errno=True)


def rename_new(source, destination):
    """Rename source to destination while destination names nothing, never replacing what took that
    name. macOS (renamex_np) and Linux (renameat2) check and rename in one step, and Windows never
    replaces a file by renaming; a filesystem that lacks that step, as exFAT on macOS, is checked right
    before the rename, the moment between the two the window that remains there."""
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, "the name is taken again", str(destination))
    if os.name == "nt":
        os.rename(source, destination)
        return
    import ctypes
    try:
        if sys.platform == "darwin":  # RENAME_EXCL
            failed = libc().renamex_np(os.fsencode(source), os.fsencode(destination), 0x4)
        else:  # AT_FDCWD for both names, RENAME_NOREPLACE
            failed = libc().renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
        code = ctypes.get_errno() if failed else 0
    except AttributeError:  # a C library without it
        code = errno.ENOSYS
    if code in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS):
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, "the name is taken again", str(destination))
        os.rename(source, destination)
    elif code:
        raise OSError(code, os.strerror(code), str(destination))


def unlink_noting(path, before, touched):
    """Unlink path, whose lstat when the run checked it was before. When other names keep its file, note
    in touched what this removal leaves them: the change time and link count, the change time the plan
    saw, and the digest of the bytes they keep, so a later action holding another name accepts exactly
    that change. A change time may not move within a clock tick (Linux's tmpfs), so a later claim also
    compares those bytes. Windows reads a change time only through a name, so there a later action
    holding another name is skipped as changed."""
    key = (before.st_dev, before.st_ino)
    if os.name == "nt" or before.st_nlink < 2:
        os.unlink(path)
        touched.pop(key, None)
        return
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:  # unreadable: removed unnoted, so a later action holding another name is skipped
        os.unlink(path)
        touched.pop(key, None)
        return
    try:
        if (os.fstat(handle).st_dev, os.fstat(handle).st_ino) != key:
            raise Refused(f"{path} is another file than the one checked")
        kept = claimed_digest(path, handle)  # what its other names hold, read before this removal
        os.unlink(path)
        after = os.fstat(handle)
    finally:
        os.close(handle)
    if after.st_nlink:
        touched[key] = (touched[key][0] if key in touched else before.st_ctime_ns, after.st_ctime_ns, after.st_nlink,
                        kept)
    else:
        touched.pop(key, None)


def remove_tree(place, action, touched):
    """Delete a quarantined tree. A file in it whose other names lie outside the action, as the plan's
    shared files tell, goes first through unlink_noting()."""
    outside = {(dev, ino) for dev, ino, _, count, nlink in action.get("shared", ()) if count < nlink}
    for directory, _, files in os.walk(place) if outside else ():
        for name in files:
            path = Path(directory) / name
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in outside:
                unlink_noting(path, info, touched)
    budget.inventory_remove(place)


def exact(text, hexed):
    return os.fsdecode(bytes.fromhex(hexed)) if hexed else text


def targets_of(action):
    """The exact paths an action touches, from the bytes the plan recorded when a name is not UTF-8."""
    base = inventory.norm(Path(exact(action["path"], action.get("path_hex"))))
    if action.get("members"):
        names = action.get("members_hex") or [None] * len(action["members"])
        return [base.parent / exact(name, hexed) for name, hexed in zip(action["members"], names)]
    return [base]


def fingerprint(targets, touched=None):
    return inventory.fingerprint(inventory.measure(targets, touched=touched))


def stage(source, staged, expected=None):
    """Copy source, a file, link or directory, to staged without following links, and verify every file:
    against expected when given, else against its source's digest. A FIFO, socket or device cannot be
    archived."""
    info = os.lstat(source)
    staged.parent.mkdir(parents=True, exist_ok=True)
    if inventory.is_link(source):
        os.symlink(os.readlink(source), staged)
    elif stat.S_ISDIR(info.st_mode):
        staged.mkdir(exist_ok=True)
        for child in sorted(os.listdir(source)):
            stage(source / child, staged / child)
    elif stat.S_ISREG(info.st_mode):
        shutil.copy2(source, staged, follow_symlinks=False)
        if sha256(staged) != (expected or sha256(source)):
            raise Refused("archived copy does not match " + ("the plan's digest" if expected else "its source") +
                          ": " + str(source))
    else:
        raise Refused("a FIFO, socket or device cannot be archived: " + str(source))


def collect(action, sources, base, name, staging):
    """Copy everything the action keeps into staging, each file verified, reading each target from
    where it now is. sources: [(where it is now, target)], one per target, a group's every member. A
    receipt is checked against the digest the plan recorded, also one inside a kept directory, on the
    copy of it that directory carries. Returns {path in the run's archive: staged copy}, only the
    outermost paths, so each is published once."""
    wanted = {}  # path in the run's archive -> (where it is now, the digest the plan recorded)

    def keep(source, relative, expected=None):
        wanted[relative] = (source, expected or wanted.get(relative, (None, None))[1])
    for record in action["preserve"] if action["action"] not in PLAIN else ():
        if record["state"] == "missing":
            continue
        if record.get("sha256") is None and record["state"] not in ("dir", "dir_unverified"):
            raise Refused("the plan could not read this receipt: " + record["path"])
        source = inventory.norm(Path(record["source"]))
        holder = next(((place, target) for place, target in sources
                       if source == target or target in source.parents), None)
        if holder is None:
            raise Refused("a preserved receipt lies outside its unit: " + record["path"])
        keep(holder[0] / source.relative_to(holder[1]), Path(record["repo"]) / record["path"], record.get("sha256"))
    for place, target in sources:
        if action["action"] == "extract-unrecognized-then-delete":
            files = list(inventory.unrecognized_files(place))
        elif action["action"] == "archive-worktree-then-remove":  # git keeps the rest of a worktree
            entries = inventory.status_entries(place, "--ignored=traditional", "--untracked-files=normal")
            if entries is None:
                raise Refused("git cannot list the worktree's ignored files")
            files = [f for code, rel in entries if code == "!!"
                     for f in inventory.unrecognized_files(place / rel.rstrip("/"))]
        else:
            files = [place] if action["action"] == "extract-all-then-delete" else []
        for path in files:
            keep(path, Path(name) / target.relative_to(base) / path.relative_to(place))
    staged = {}
    if wanted:
        made(staging)  # and the run's archive above it
    for relative, (source, expected) in sorted(wanted.items()):
        if not any(other in relative.parents for other in wanted):
            stage(source, staging / relative, expected)
            staged[relative] = staging / relative
    for relative, (_, expected) in sorted(wanted.items()):
        if expected and relative not in staged and inventory.read_receipt(staging / relative)[0] != expected:
            raise Refused("archived copy does not match the plan's digest: " + relative.as_posix())
    if action["action"] == "extract-all-then-delete":
        approved = {Path(name) / target.relative_to(base) for _, target in sources}
        verified = {r for r in approved if r in staged or any(other in r.parents for other in staged)}
        if verified != approved:
            raise Refused("not every approved member was archived: " +
                          ", ".join(sorted(r.as_posix() for r in approved - verified)))
    return staged


def same(one, other):
    if inventory.is_link(one) or inventory.is_link(other):
        return inventory.is_link(one) and inventory.is_link(other) and os.readlink(one) == os.readlink(other)
    return one.is_file() and other.is_file() and sha256(one) == sha256(other)


def publish(staged, archive):
    """Move each verified copy into the run's archive directory. Nothing there is ever overwritten: the
    same content already in place, from an earlier attempt at this plan, is kept as it is; other content
    stops the action. Returns the archived paths."""
    def place(source, final):
        if not inventory.is_link(source) and source.is_dir():
            final.mkdir(parents=True, exist_ok=True)
            for child in sorted(source.iterdir()):
                place(child, final / child.name)
        elif os.path.lexists(final):
            if not same(source, final):
                raise Refused("the archive already holds other content at " + str(final))
        else:
            final.parent.mkdir(parents=True, exist_ok=True)
            os.rename(source, final)
    for relative, source in sorted(staged.items()):
        place(source, archive / relative)
    return [relative.as_posix() for relative in sorted(staged)]


def git(cwd, *args, env=None):
    """git with no hook and no fsmonitor: a cleanup runs no program a repository names."""
    return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
                           "-c", "user.name=yuki-v41-cleanup", "-c", "user.email=cleanup@localhost",
                           "-c", "commit.gpgsign=false", "-C", str(cwd), *args], capture_output=True, text=True,
                          errors="replace", env=env)


def worktree_repo(action, target):
    recorded = (action.get("git") or {}).get("repo")
    if recorded:
        return Path(recorded)
    common = git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common.stdout.strip()).parent if common.returncode == 0 else None


def index_state(place, scratch):
    """What a worktree's git state holds now: HEAD, the digest of its index file and the tree that index
    holds. place gives the worktree's own git directory and index file; both are read through that
    directory, so the work tree may have moved, and the index from a copy in scratch, as write-tree may
    rewrite the index it reads. Returns the state and the copy."""
    copy = scratch / "index"
    copy.unlink(missing_ok=True)
    try:
        data = Path(place["index"]).read_bytes()
        copy.write_bytes(data)
    except FileNotFoundError:
        data = None
    env = {**os.environ, "GIT_DIR": place["git_dir"], "GIT_INDEX_FILE": str(copy)}
    found = [git(place["git_dir"], *args, env=env) for args in (("rev-parse", "--verify", "HEAD^{commit}"),
                                                                ("rev-parse", "--verify", "HEAD^{tree}"),
                                                                ("write-tree",))]
    if any(done.returncode for done in found):
        raise Skipped("git cannot read the worktree's HEAD or index: " +
                      " ".join(done.stderr.strip() for done in found)[:200])
    head, head_tree, staged = (done.stdout.strip() for done in found)
    return {"head": head, "head_tree": head_tree, "staged_tree": staged,
            "index_sha256": hashlib.sha256(data).hexdigest() if data is not None else None}, copy


def worktree_place(tree):
    """A worktree's own git directory and index file, read while it is where git registered it."""
    found = [git(tree, "rev-parse", "--path-format=absolute", *args) for args in (("--git-dir",),
                                                                                  ("--git-path", "index"))]
    if any(done.returncode for done in found):
        raise Skipped("git cannot find the worktree's git directory")
    return {"git_dir": found[0].stdout.strip(), "index": found[1].stdout.strip()}


def record_index(tree, temporary):
    """What index_moved() later compares, for a worktree that goes without an archive."""
    place = worktree_place(tree)
    with tempfile.TemporaryDirectory(dir=made(temporary)) as scratch:
        recorded, _ = index_state(place, Path(scratch))
    return {**recorded, **place}


def unapproved(action, state, repo):
    """Why a worktree's git state is not one its plan approved, or None. Its HEAD must be the plan's, never
    one read during the run; a removal without an archive also needs every staged change committed and
    HEAD inside one of the plan's integration refs."""
    planned = action.get("git") or {}
    if state["head"] != planned.get("head"):
        return "the worktree's HEAD is not the one its plan approved"
    if action["action"] != "archive-worktree-then-remove":
        if state["staged_tree"] != state["head_tree"]:
            return "the worktree's index holds changes HEAD does not"
        if not inventory.contained(repo, state["head"], planned.get("integration_refs") or []):
            return "none of the plan's integration refs holds the worktree's HEAD any longer"
    return None


def index_moved(action, recorded, repo, temporary):
    """Why the worktree may not go now, or None: its HEAD, index file or the tree that index holds differ
    from what recorded saw, or its state is no longer one its plan approved. Git offers no lock that holds
    across `git worktree remove`: a change after this check and before git's own removal of the worktree's
    record is the window that remains, which keep_record() lets an operator recover."""
    with tempfile.TemporaryDirectory(dir=made(temporary)) as scratch:
        now, _ = index_state(recorded, Path(scratch))
    changed = [name for name in ("head", "index_sha256", "staged_tree") if now[name] != recorded[name]]
    if changed:
        return "the worktree's " + ", ".join(changed) + " changed after its record was taken"
    return unapproved(action, now, repo)


def keep_record(git_dir, under):
    """Copy a worktree's own git directory, <repository>/.git/worktrees/<name>, each file verified, into a
    new numbered directory under `under` in the run's archive, right before git drops it, so whatever git
    writes there after the last check can be recovered. Returns where the copy is."""
    under, attempt = made(under), 1
    while True:  # each attempt at the action keeps its own copy
        try:
            os.mkdir(under / str(attempt))
            break
        except FileExistsError:
            attempt += 1
    copy = under / str(attempt) / Path(git_dir).name
    stage(Path(git_dir), copy)
    return copy


def archive_worktree(tree, repo, ref, temporary, approved):
    """Record a worktree under ref through git's plumbing, leaving its HEAD, index and files as they are:
    a commit of its staged content on HEAD, and on that one a commit of every file git does not ignore
    as it is on disk, both written from a copy of its index made in temporary, the host's measured
    env_root/tmp. A ref an earlier attempt at the same action left is reused when it holds the same
    content, and never moved. A worktree holding a submodule or another repository is skipped, as its
    archive would keep only that repository's commit id. Returns the ref and what the archive recorded:
    the worktree's git directory and index file, its HEAD, the index's digest and the tree it holds. A HEAD
    other than approved, the plan's, is skipped before anything is recorded."""
    def run(*args, env=None):
        done = git(tree, *args, env=env)
        if done.returncode:
            raise Skipped("git could not archive the worktree: " + done.stderr.strip()[:200])
        return done.stdout.strip()
    place = worktree_place(tree)
    with tempfile.TemporaryDirectory(dir=made(temporary)) as scratch:
        recorded, copy = index_state(place, Path(scratch))
        if recorded["head"] != approved:
            raise Skipped("the worktree's HEAD is not the one its plan approved")
        env = {**os.environ, "GIT_INDEX_FILE": str(copy)}
        run("-c", "core.splitIndex=false", "add", "-A", env=env)
        working = run("write-tree", env=env)
    head, staged = recorded["head"], recorded["staged_tree"]
    recorded.update(place)
    for tree_id in (staged, working):
        if any(line.startswith("160000 ") for line in run("ls-tree", "-r", tree_id).splitlines()):
            raise Skipped("the worktree holds a submodule or another repository, which its archive cannot keep")
    if git(repo, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
        held = [git(repo, "rev-parse", "--verify", "--quiet", ref + suffix).stdout.strip()
                for suffix in ("^{tree}", "^1^{tree}", "^1^1")]
        if held != [working, staged, head]:
            raise Refused("the archive ref already holds other content: " + ref)
        return ref, recorded
    first = run("commit-tree", staged, "-p", head, "-m", "v4.1 cleanup archive: staged content")
    last = run("commit-tree", working, "-p", first, "-m", "v4.1 cleanup archive: working content")
    if git(repo, "update-ref", ref, last, "").returncode:
        raise Refused("could not record the archive ref " + ref)
    return ref, recorded


def checkout_changed(action, target):
    """Why a checkout may no longer go as planned, or None. Locking it, moving HEAD, or a status
    or integration change since planning stops a plain removal; an archive tolerates edits but stops
    at what it cannot keep, whether the plan or this recheck finds it. Ignored files the plan
    preserves first do not hold a checkout back."""
    planned = action.get("git") or {}
    locked = False
    if action["kind"] == "worktree":
        listed = inventory.worktrees(Path(planned["repo"])) if planned.get("repo") else None
        if listed is None:
            return "git cannot list the repository's worktrees"
        mine = [w for w in listed if inventory.norm(Path(w["worktree"])) == target]
        if not mine:
            return "no longer a registered worktree"
        locked = "locked" in mine[0]
    now = inventory.git_checkout_unit(target, action["kind"], planned.get("integration_refs") or [], locked=locked)
    if now.get("head") is None or now["head"] != planned.get("head"):
        return "HEAD moved since planning" if now.get("head") else "git cannot read the checkout"
    if locked:
        return "worktree locked since planning"
    reasons = set(now["reasons"])
    if action["action"] == "archive-worktree-then-remove":
        if {"git_status_failed", "git_query_failed"} & reasons:
            return "git cannot read the worktree"
        stops = ARCHIVE_STOPS & (reasons | set(action["reasons"]))
        return "the archive cannot keep this worktree: " + ", ".join(sorted(stops)) if stops else None
    if "ignored_unrecognized_files" in reasons and inventory.uncovered_ignored(target, action["preserve"]) == []:
        reasons.discard("ignored_unrecognized_files")
    if reasons:
        return "no longer reclaimable: " + ", ".join(sorted(reasons))
    return None


def apply(plan, approve, host, apply=False, probe=None):
    """Run the plan: its path, read and checked here, or the plan ready() returned for it, used as it is.
    freed_bytes counts, from the plan's measure, each applied action's own files and a shared file
    once the applied actions took its last name."""
    if isinstance(plan, Checked) and plan.approve == approve:
        rooted(apply, probe)
    else:
        plan = ready(plan, approve, apply, probe)
    accepted = (plan.get("open_probe") or {}).get("accepted_gaps")
    archive = Path(host["archive"]) / approve[:16]  # each approved plan archives into its own directory
    report = {"plan_sha256": approve, "applied": apply, "archive": str(archive), "actions": [], "freed_bytes": 0}
    standing = standing_roots(host)
    touched = {}  # (device, inode) -> what unlink_noting() noted: this run's own removals of other names

    def act(index, action, entry):
        """Recheck and run one action, recording its result in entry; True when it applied."""
        if action["action"] not in RECLAIM:
            entry["result"] = "untouched"
            return False
        targets = targets_of(action)
        reason = unfit(action) or refusal(action, host, targets, standing)
        if reason:
            entry.update(result="refused", reason=reason)
            return False
        if not any(t.exists() for t in targets):
            slot = Path(host["controlled_root"]) / "quarantine" / f"{approve[:16]}-{index}"
            entry.update(result="skipped", reason="gone since planning" + (
                f"; an earlier attempt left it in quarantine at {slot}" if slot.is_dir() and os.listdir(slot) else ""))
            return False
        now = fingerprint(targets, touched)
        if action["fingerprint"].get("identity") is None or now["identity"] is None:
            entry.update(result="skipped", reason="identity unverifiable")
            return False
        if now != action["fingerprint"]:
            entry.update(result="skipped", reason="changed since planning", planned=action["fingerprint"], now=now)
            return False
        found = (probe or inventory.default_probe)([str(t) for t in targets])
        held = [h for handles in found["held"].values() for h in handles]
        if held:
            entry.update(result="skipped", reason="in use", handles=held[:5])
            return False
        if inventory.unaccepted(found, accepted) or set(found.get("incomplete_paths") or ()):
            entry.update(result="skipped", reason="open-file probe incomplete")
            return False
        target = targets[0]
        is_tree = action["kind"] == "worktree"
        if action["kind"] in ("worktree", "clone"):
            changed = checkout_changed(action, target)
            if changed:
                entry.update(result="skipped", reason=changed)
                return False
        if not apply:
            entry["result"] = "would apply"
            return False
        base, name = owner(target, host)
        staging = archive / ".staging" / str(index)
        repo = worktree_repo(action, target) if is_tree else None
        temporary = Path(host["env_root"]) / "tmp" if is_tree else None
        slot = f"{approve[:16]}-{index}"
        place, moved, claimed, pinned = target, None, [], []
        try:
            if staging.exists():  # unpublished copies from an attempt that stopped
                budget.inventory_remove(staging)
            if is_tree:  # git reads a worktree where it registered it, before the tree moves
                staged = collect(action, [(target, target)], base, name, staging)
                if action["action"] == "archive-worktree-then-remove":
                    entry["archive_ref"], recorded = archive_worktree(
                        target, repo, f"refs/archive/v41/{approve[:16]}/{index}", temporary,
                        (action.get("git") or {}).get("head"))
                else:
                    recorded = record_index(target, temporary)
                wrong = unapproved(action, recorded, repo)
                if wrong:
                    raise Skipped(wrong)
            if len(targets) == 1 and not inventory.is_link(target) and target.is_dir():
                place = moved = quarantine(target, host, slot)
            elif action["kind"] in ("worktree", "clone"):
                raise Skipped("no longer a directory")
            else:  # a file, or every member of a group, each claimed into the unit's quarantine slot
                claim(targets, action["fingerprint"], host, slot, touched, claimed, pinned)
            if not is_tree:
                staged = collect(action, [(place, target)] if moved else [(item.place, item.target) for item in claimed],
                                 base, name, staging)
            # the copies are of what the plan approved, and nothing reached the unit while they were made
            if moved and fingerprint([place], touched) != action["fingerprint"] or not all(
                    unchanged(item) for item in claimed):
                raise Skipped("changed while archiving")
            entry["archived"] = publish(staged, archive)
            if is_tree:  # git drops its record of the worktree; its files are already in quarantine
                wrong = index_moved(action, recorded, repo, temporary)
                if wrong:
                    raise Skipped(wrong)
                entry["git_record"] = str(keep_record(recorded["git_dir"], archive / ".worktree-records" / str(index)))
                removed = git(repo, "worktree", "remove", str(target))
                if removed.returncode:
                    raise Skipped("git refused: " + removed.stderr.strip()[:200])
            # from here what a failure leaves stays in quarantine, reported; only what was quarantined and
            # matched goes, a directory recursively only when it is the tree whose fingerprint matched
            going, moved, claimed = claimed, None, []
            try:
                if place != target:
                    remove_tree(place, action, touched)
                for item in going:
                    unlink_noting(item.place, item.info, touched)
                (place if place != target else going[0][0]).parent.rmdir()
            except (OSError, Refused) as error:
                raise Refused(f"the delete stopped in quarantine, where the rest stays at "
                              f"{(place if place != target else going[0][0]).parent}: {error}")
        except Exception as error:
            result, reason = ("skipped" if isinstance(error, Skipped) else "failed"), str(error)
            if moved or claimed:
                try:
                    restore(moved, target) if moved else release(claimed)
                    reason += "; moved back from quarantine"
                except (OSError, Refused) as stuck:
                    result, reason = "failed", f"{reason}; it stays in quarantine at " \
                                               f"{(moved or claimed[0][0]).parent}: {stuck}"
            entry.update(result=result, reason=reason)
            return False
        finally:  # a failure here leaves the action's own result as it is
            for handle in pinned:
                os.close(handle)
            try:
                if staging.exists():
                    budget.inventory_remove(staging)
            except OSError as error:
                entry["staging"] = f"its staged copies stay at {staging}: {error}"
        entry["result"] = "applied"
        return True

    went = []
    for index, action in enumerate(plan["actions"]):
        entry = {"path": action["path"], "action": action["action"]}
        report["actions"].append(entry)
        try:
            if act(index, action, entry):
                went.append((entry, action))
        except Exception as error:  # unforeseen: this action fails, and the run and its report go on
            entry.update(result="failed", reason=f"{type(error).__name__}: {error}")
    for (entry, _), amount in zip(went, freed([action for _, action in went])):
        entry["freed_bytes"] = amount
        report["freed_bytes"] += amount
    report["in_quarantine"] = held_in_quarantine(host)
    return report


def held_in_quarantine(host):
    """Every quarantine slot that still holds a tree, from this run or an earlier one: each waits for
    review, and a later run of its plan skips its unit."""
    root = Path(host["controlled_root"]) / "quarantine"
    try:
        if inventory.is_link(root) or not root.is_dir():
            return []
        return sorted(str(slot) for slot in root.iterdir()
                      if not inventory.is_link(slot) and slot.is_dir() and any(slot.iterdir()))
    except OSError as error:  # the report still goes out, naming what could not be read
        return [f"{root} cannot be listed: {error}"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["plan", "decide", "apply"])
    parser.add_argument("plan", type=Path, nargs="?")
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--accept-gaps", type=Path)
    parser.add_argument("--approve")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--host")
    args = parser.parse_args()
    if args.command == "apply" and (args.plan is None or not args.approve):
        parser.error("apply needs PLAN and --approve SHA256, the digest of the plan's exact bytes")
    if args.command == "plan":
        accepted = json.loads(args.accept_gaps.read_text(encoding="utf-8")) if args.accept_gaps else None
        units = inventory.scan(inventory.host_roots(inventory.host_name()), accepted_gaps=accepted)
        args.out.write_text(json.dumps(inventory.plan(units), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(args.out, sha256(args.out))
        return 0
    if args.command == "decide":
        decide(args.plan, args.reviews, args.out)
        print(args.out, sha256(args.out))
        return 0
    args.plan = ready(args.plan, args.approve, args.apply)  # read and checked once, before the slot is taken
    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots(), args.host)
    if not args.apply:  # a dry run changes nothing: it takes no slot, so it never runs a recovery
        report = apply(args.plan, args.approve, cfg, apply=False)
    else:
        with budget.Lease(cfg["lock"], "cleanup", policy, cfg):
            report = apply(args.plan, args.approve, cfg, apply=True)
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8")
    counts = {}
    for entry in report["actions"]:
        counts[entry["result"]] = counts.get(entry["result"], 0) + 1
    print(json.dumps({"applied": args.apply, "results": counts, "freed_bytes": report["freed_bytes"],
                      "in_quarantine": report["in_quarantine"]}, ensure_ascii=False))
    return 1 if counts.get("failed") or any("staging" in entry for entry in report["actions"]) else 0


if __name__ == "__main__":
    sys.exit(main())
