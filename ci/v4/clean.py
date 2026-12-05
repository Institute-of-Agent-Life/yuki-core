"""Apply an approved CORE-059 cleanup plan, one rechecked action at a time.

python ci/v4/clean.py plan --out PLAN [--accept-gaps FILE]          # inventory this host, a dry run
python ci/v4/clean.py decide PLAN --reviews REVIEWS --out DECIDED   # turn reviewed units into actions
python ci/v4/clean.py apply DECIDED --approve SHA256 [--apply] [--report OUT]

The plan's exact bytes must hash to --approve. Without --apply nothing changes. Each action is
refused outside the host's repositories and controlled root, inside a protected root, or on a
link; it is skipped when its fingerprint, worktree status or open files changed since planning, or
when the open-file probe meets a process it cannot inspect that the plan did not accept.
--accept-gaps names those processes ({"identities": [[uid, executable], ...], "reason": ...}); a
process whose executable cannot be read is never accepted. An accepted process is trusted by
identity alone: a file it holds open is deleted anyway, and whatever it writes there afterwards is
lost when it closes the file. The operator accepts that risk.
Receipts and files that are not known build output are copied to the archive and verified before
any deletion. A checkout is rechecked (lock, HEAD, status, integration) right before it goes; a
worktree is removed only through `git worktree remove`, never forced.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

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


class Refused(Exception):
    """The plan or an action may not be applied."""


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


def decide(plan_path, reviews_path, out_path):
    """Write a new plan where each reviewed unit carries the operator's decision and reason."""
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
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
    plan["projected_freed_bytes"] = sum(freed([a for a in plan["actions"] if a["action"] in RECLAIM]))
    Path(out_path).write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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


def refusal(action, host, targets):
    for target in targets:
        base, _ = owner(target, host)
        if base is None:
            return "outside the host's repositories and controlled root"
        for protected in host["protected"]:
            protected = inventory.norm(protected)
            if target == protected or protected in target.parents or target in protected.parents:
                return "inside or around a protected root"
        if inventory.is_link(target):
            return "a link; links are never deleted by a plan"
    return None


def exact(text, hexed):
    return os.fsdecode(bytes.fromhex(hexed)) if hexed else text


def targets_of(action):
    """The exact paths an action touches, from the bytes the plan recorded when a name is not UTF-8."""
    base = inventory.norm(Path(exact(action["path"], action.get("path_hex"))))
    if action.get("members"):
        names = action.get("members_hex") or [None] * len(action["members"])
        return [base.parent / exact(name, hexed) for name, hexed in zip(action["members"], names)]
    return [base]


def fingerprint(targets):
    return inventory.fingerprint(inventory.measure(targets))


def copy_into_archive(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, destination, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copy2(source, destination)


def extract(action, host, base, name, what):
    """Copy what the action keeps into the archive and verify it. Returns archived relative paths."""
    archive = Path(host["archive"]) / name
    target = targets_of(action)[0]
    kept = []
    if what == "preserved":
        for record in action["preserve"]:
            if record["state"] not in ("verified", "present", "dir"):
                continue
            source = Path(record["source"])
            destination = Path(host["archive"]) / record["repo"] / record["path"]
            copy_into_archive(source, destination)
            expected = record["sha256"] if record["state"] == "verified" else \
                sha256(source) if record["state"] == "present" else None
            if expected and sha256(destination) != expected:
                raise Refused("archived receipt does not match its digest: " + record["path"])
            kept.append(record["path"])
    elif what in ("unrecognized", "ignored"):
        if what == "unrecognized":
            files = inventory.unrecognized_files(target)
        else:  # a worktree's ignored files that are not known build output; git keeps the rest
            entries = inventory.status_entries(target, "--ignored=traditional") or []
            files = (f for code, rel in entries if code == "!!"
                     for f in inventory.unrecognized_files(target / rel.rstrip("/")))
        for path in files:
            relative = path.relative_to(base)
            copy_into_archive(path, archive / relative)
            if sha256(archive / relative) != sha256(path):
                raise Refused("archived file does not match: " + str(relative))
            kept.append(relative.as_posix())
    elif what == "all":
        relative = target.relative_to(base)
        copy_into_archive(target, archive / relative)
        if fingerprint([archive / relative])["logical_bytes"] != fingerprint([target])["logical_bytes"]:
            raise Refused("archive copy is incomplete: " + str(relative))
        kept.append(relative.as_posix())
    return kept


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=yuki-v41-cleanup", "-c", "user.email=cleanup@localhost",
                           "-c", "commit.gpgsign=false", "-C", str(cwd), *args], capture_output=True, text=True)


def worktree_repo(action, target):
    recorded = (action.get("git") or {}).get("repo")
    if recorded:
        return Path(recorded)
    common = git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common.stdout.strip()).parent if common.returncode == 0 else None


def archive_worktree(target, repo):
    """Commit everything the worktree holds onto a detached HEAD and keep it under refs/archive."""
    for step in (["checkout", "-q", "--detach"], ["add", "-A"]):
        if git(target, *step).returncode:
            raise Refused("could not stage the worktree for archiving")
    if git(target, "diff", "--cached", "--quiet").returncode:
        if git(target, "commit", "-q", "--no-verify", "-m", "archive: v4.1 Phase 0 cleanup").returncode:
            raise Refused("could not commit the worktree for archiving")
    head = git(target, "rev-parse", "HEAD").stdout.strip()
    ref = "refs/archive/v41/" + target.name
    suffix = 1
    while git(repo, "show-ref", "--verify", "--quiet", ref).returncode == 0:
        suffix += 1
        ref = f"refs/archive/v41/{target.name}-{suffix}"
    if git(repo, "update-ref", ref, head).returncode:
        raise Refused("could not record the archive ref")
    return ref


def checkout_changed(action, target):
    """Why a checkout may no longer go as planned, or None. Locking it, moving HEAD, or a status
    or integration change since planning stops a plain removal; an archive tolerates edits.
    Ignored files the plan preserves first do not hold a checkout back."""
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
        failed = {"git_status_failed", "git_query_failed"} & reasons
        return "git cannot read the worktree" if failed else None
    if "ignored_unrecognized_files" in reasons and inventory.uncovered_ignored(target, action["preserve"]) == []:
        reasons.discard("ignored_unrecognized_files")
    if reasons:
        return "no longer reclaimable: " + ", ".join(sorted(reasons))
    return None


def apply(plan_path, approve, host, apply=False, probe=None):
    """freed_bytes counts, from the plan's measure, each applied action's own files and a shared file
    once the applied actions took its last name."""
    data = Path(plan_path).read_bytes()
    if hashlib.sha256(data).hexdigest() != approve:
        raise Refused("the plan's digest is not the approved one")
    plan = json.loads(data)
    if plan.get("dry_run") is not True or plan.get("format") != 2:
        raise Refused("not a CORE-059 dry-run plan")
    accepted = (plan.get("open_probe") or {}).get("accepted_gaps")
    report = {"plan_sha256": approve, "applied": apply, "actions": [], "freed_bytes": 0}
    went = []
    for action in plan["actions"]:
        entry = {"path": action["path"], "action": action["action"]}
        report["actions"].append(entry)
        if action["action"] not in RECLAIM:
            entry["result"] = "untouched"
            continue
        targets = targets_of(action)
        reason = unfit(action) or refusal(action, host, targets)
        if reason:
            entry.update(result="refused", reason=reason)
            continue
        if not any(t.exists() for t in targets):
            entry.update(result="skipped", reason="gone since planning")
            continue
        now = fingerprint(targets)
        if action["fingerprint"].get("identity") is None or now["identity"] is None:
            entry.update(result="skipped", reason="identity unverifiable")
            continue
        if now != action["fingerprint"]:
            entry.update(result="skipped", reason="changed since planning", planned=action["fingerprint"], now=now)
            continue
        found = (probe or inventory.default_probe)([str(t) for t in targets])
        held = [h for handles in found["held"].values() for h in handles]
        if held:
            entry.update(result="skipped", reason="in use", handles=held[:5])
            continue
        if inventory.unaccepted(found, accepted) or set(found.get("incomplete_paths") or ()):
            entry.update(result="skipped", reason="open-file probe incomplete")
            continue
        target = targets[0]
        is_tree = action["kind"] == "worktree"
        if action["kind"] in ("worktree", "clone"):
            changed = checkout_changed(action, target)
            if changed:
                entry.update(result="skipped", reason=changed)
                continue
        if not apply:
            entry["result"] = "would apply"
            continue
        base, name = owner(target, host)
        try:
            if action["action"].startswith("extract-preserved"):
                entry["archived"] = extract(action, host, base, name, "preserved")
            elif action["action"] == "extract-unrecognized-then-delete":
                entry["archived"] = extract(action, host, base, name, "unrecognized")
            elif action["action"] == "extract-all-then-delete":
                entry["archived"] = extract(action, host, base, name, "all")
            if is_tree:
                repo = worktree_repo(action, target)
                if action["action"] == "archive-worktree-then-remove":
                    entry["archived"] = extract(action, host, base, name, "ignored")
                    entry["archive_ref"] = archive_worktree(target, repo)
                removed = git(repo, "worktree", "remove", str(target))
                if removed.returncode:
                    entry.update(result="skipped", reason="git refused: " + removed.stderr.strip()[:200])
                    continue
                if target.exists():  # ignored files git left behind belong to the removed worktree
                    budget.inventory_remove(target)
            else:
                for path in targets:
                    budget.inventory_remove(path)
        except (OSError, Refused) as error:
            entry.update(result="failed", reason=str(error))
            continue
        entry["result"] = "applied"
        went.append((entry, action))
    for (entry, _), amount in zip(went, freed([action for _, action in went])):
        entry["freed_bytes"] = amount
        report["freed_bytes"] += amount
    return report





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
    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots(), args.host)
    with budget.Lease(cfg["lock"], "cleanup", policy, [cfg["controlled_root"] / "tmp"]):
        report = apply(args.plan, args.approve, cfg, apply=args.apply)
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text, encoding="utf-8")
    counts = {}
    for entry in report["actions"]:
        counts[entry["result"]] = counts.get(entry["result"], 0) + 1
    print(json.dumps({"applied": args.apply, "results": counts, "freed_bytes": report["freed_bytes"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
