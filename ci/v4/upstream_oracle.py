"""Upstream 0171 behavior oracle pinned at A1 for the v4.1 delta cards (CORE-062).

fetch() reads only the blobs it needs from GitHub through `gh api` and rewrites
baseline/v4/upstream-0171.lock.json and baseline/v4/delta-oracles/. check() needs
no network: it recomputes every hash and DDL location from the committed bytes and
rejects retired behavior, evidence that is claimed but absent, and truncated sources.

Upstream Alembic revisions and the Rust schema reader are separate sequences; the
semantic map joins them by meaning, never by number.

python ci/v4/upstream_oracle.py fetch    # rewrite the lock and oracles from A1
python ci/v4/upstream_oracle.py check    # offline verification; exit 1 on any problem
"""

import ast
import base64
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "YuanYeYouTao/Yuki"
A0 = "329ca7c487414d2f54ddd98ff4727446ed2446cd"
A1 = "b4d04bf937150fa0b4e724acd1dfb365338e1faf"
LOCK = "baseline/v4/upstream-0171.lock.json"
ORACLES = "baseline/v4/delta-oracles"
MIGRATION_MAP = "docs/taskbook/v4.1/audit/migration-map.json"
COMPARE = "docs/taskbook/v4.1/audit/source/upstream-yuki-delta/compare-329ca7c-to-HEAD.json"
MIGRATIONS_DIR = "migrations/versions"
VERSIONS = [f"{n:04d}" for n in range(157, 172)]
# GitHub's compare API lists at most 300 changed files for a whole comparison.
COMPARE_FILE_CAP = 300

# Behavior the current oracle must never carry again, keyed by (entry id, value).
RETIRED = {
    ("builtin_tools", "execute_code"): "Code Mode left the tool contract in revision 41 (#573); 0167 drops its indexes",
    ("builtin_tools", "lookup_tools"): "Code Mode left the tool contract in revision 41 (#573)",
    ("own_line_role", "user"): "the #749 user projection was reverted by #752 and migration 0170",
    ("client_api_revision", 9): "rev9 DTOs are a historical compatibility cell; the current Client API is rev 15",
}

# Owning card of each migration's data, and what upstream marks as derived in it.
REBUILDABLE_MEANS = ("objects the migration creates or changes that upstream marks as derived (an index, a "
                     "trigger, a derived view or a backfilled column): dropping and rebuilding them loses no "
                     "original fact")
OWNERS = {
    "0157": ("CORE-072", ("ix_qq_official_messages_ref", "ix_qq_official_messages_reply",
                          "ix_qq_official_messages_inbound")),
    "0158": ("CORE-064", ("protocol_refs_closed_work",)),
    "0159": ("CORE-064", ("instance_id", "native_session_id", "ix_external_agent_events_session")),
    "0160": ("CORE-071", ("ix_proactive_turns_state", "ix_proactive_turns_person_started", "ix_watchdog_issues_turn")),
    "0161": ("CORE-065", ()),
    "0162": ("CORE-068", ("memory_resident_sets", "uq_memory_resident_sets_owner")),
    "0163": ("CORE-068", ()),
    "0164": ("CORE-069", ("memory_profiles", "memory_profile_versions", "memory_space_members",
                          "ix_memory_space_members_person", "memory_resident_sets", "uq_memory_resident_sets_owner")),
    "0165": ("CORE-068", ("memory_episode_indexes", "uq_memory_episode_indexes_private",
                          "uq_memory_episode_indexes_space", "ix_memory_facts_supersedes_id")),
    "0166": ("CORE-069", ("topics_json",)),
    "0167": ("CORE-063", ("ix_runtime_effects_parent", "ux_runtime_effects_child_ordinal",
                          "ux_runtime_effects_engine_call")),
    "0168": ("CORE-071", ("ix_autonomy_runs_active", "ix_autonomy_runs_reconcile",
                          "trg_autonomy_initiative_runs_presence_id_kind_{event}",
                          "ix_memory_tool_receipts_initiative", "ix_memory_tool_receipts_canonical_person_id",
                          "uq_memory_tool_receipts_source_call", "ix_memory_tool_receipts_canonical_space_id",
                          "ix_memory_tool_receipts_conversation_created", "ix_memory_tool_receipts_expires")),
    "0169": ("CORE-067", ("prompt_projection_chunks", "prompt_projections")),
    "0170": ("CORE-067", ("prompt_projection_chunks", "prompt_projections")),
    "0171": ("CORE-067", ("prompt_projections", "ix_chat_events_unreferenced_outbound")),
}

TRUNCATED = {
    "compare": (f"GitHub's compare API lists at most {COMPARE_FILE_CAP} changed files, so this summary is not "
                "the changed tree; CORE-063 to CORE-073 read their own domain diffs"),
    "commits": "the compare lists fewer commits than it counts",
    "tree": "the tree listing came back truncated",
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def tree_sha(entries):
    """Git tree object hash from `<mode> <type> <sha>\\t<name>` lines in listing order."""
    body = b""
    for line in entries:
        meta, name = line.split("\t", 1)
        mode, _, sha = meta.split()
        body += mode.lstrip("0").encode() + b" " + name.encode() + b"\0" + bytes.fromhex(sha)
    return hashlib.sha1(b"tree %d\0" % len(body) + body).hexdigest()


def hashes(data):
    return {"blob_sha": blob_sha(data), "bytes": len(data), "sha256": sha256(data)}


def ddl(data):
    """Revision chain, top-level definitions and every schema/data statement with its lines."""
    text = data.decode("utf-8")
    tree = ast.parse(text)
    chain, definitions, statements = {}, [], []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("revision", "down_revision"):
                chain[name] = ast.literal_eval(node.value)
                continue
            if name in ("branch_labels", "depends_on"):
                continue
        elif isinstance(node, ast.FunctionDef):
            name = node.name
            statements += function_statements(text, node)
        else:
            continue
        definitions.append({"name": name, "lines": [node.lineno, node.end_lineno]})
    docstring = ast.get_docstring(tree)
    return {"revision": chain.get("revision"), "down_revision": chain.get("down_revision"),
            "summary": docstring.splitlines()[0] if docstring else None,
            "definitions": definitions, "statements": statements}


def function_statements(text, function):
    """Calls on `op`, on a batch_alter_table alias, and execute calls on a connection."""
    batches = {item.optional_vars.id for node in ast.walk(function) if isinstance(node, ast.With)
               for item in node.items if isinstance(item.optional_vars, ast.Name)
               and isinstance(item.context_expr, ast.Call)
               and ast.unparse(item.context_expr.func) == "op.batch_alter_table"}
    found = []
    for node in ast.walk(function):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)):
            continue
        receiver, method = node.func.value.id, node.func.attr
        if ((receiver == "op" and method not in ("get_bind", "batch_alter_table")) or receiver in batches
                or (receiver != "op" and method in ("execute", "exec_driver_sql"))):
            found.append({"function": function.name, "call": receiver + "." + method,
                          "lines": [node.lineno, node.end_lineno],
                          "source": " ".join(ast.get_source_segment(text, node).split())[:100]})
    return sorted(found, key=lambda statement: statement["lines"])


def pattern(regex, cast=str):
    compiled = re.compile(regex, re.MULTILINE)

    def read(text):
        match = compiled.search(text)
        return (cast(match.group(1)), match) if match else (None, None)
    return read


def tool_names(text):
    match = re.search(r"内置 (\d+) 个模型工具（工具合同 \d+）：(.*?)。本机编码", text, re.DOTALL)
    if not match:
        return None, None
    names = re.findall(r"`(\w+)`", match.group(2))
    return (names if len(names) == int(match.group(1)) else None), match


def enum_values(name):
    compiled = re.compile(rf'^class {name}\(StrEnum\):\n    """[^\n]*"""\n\n((?:    \w+ = "\w+"\n)+)', re.MULTILINE)

    def read(text):
        match = compiled.search(text)
        return (re.findall(r'= "(\w+)"', match.group(1)), match) if match else (None, None)
    return read


# Fact id: (upstream path at A1, the taskbook's claim or None, how the value is read).
FACTS = {
    "builtin_tools": ("docs/architecture/tool-kernel.md", 27, tool_names),
    "tool_contract_version": ("src/yuki/services/main_agent_contract.py", 41, pattern(r'"version": (\d+),', int)),
    "client_api_revision": ("src/yuki/client_api/version.py", 15, pattern(r"^CLIENT_API_REVISION = (\d+)$", int)),
    "plugin_api_version": ("src/yuki_plugin_sdk/api.py", "9.0", pattern(r'^PLUGIN_API_VERSION = "([^"]+)"$')),
    "connector_version": ("packages/yuki-agent-connector/pyproject.toml", "0.10.1",
                          pattern(r'^version = "([^"]+)"$')),
    "connector_wire_revision": ("packages/yuki-agent-connector/src/yuki_agent_connector/__init__.py", 4,
                                pattern(r"^PROTOCOL_VERSION = (\d+)$", int)),
    "bot_connector_protocol": ("src/yuki/external_agents/service.py", 4,
                               pattern(r"^CONNECTOR_PROTOCOL = (\d+)$", int)),
    "own_line_role": ("src/yuki/event_prompt.py", "assistant",
                      pattern(r'role="(\w+)" if row\.direction == "outbound"')),
    "model_protocols": ("src/yuki/model_runtime/models.py", None, enum_values("ModelProtocol")),
}


def agrees(claim, value):
    """A count claim is checked against the number of listed items."""
    if claim is None:
        return value is not None
    if isinstance(value, list) and isinstance(claim, int):
        return len(value) == claim
    return value == claim


def read_fact(fact_id, path, sha, text):
    _, claim, reader = FACTS[fact_id]
    value, match = reader(text)
    fact = {"id": fact_id, **({} if claim is None else {"claim": claim})}
    if match is None:
        return {**fact, "status": "pending", "reason": "the reader found no value in this blob",
                "source": {"path": path, "blob_sha": sha}}
    first = text.count("\n", 0, match.start()) + 1
    last = text.count("\n", 0, match.end() - 1) + 1
    excerpt = "".join(text.splitlines(keepends=True)[first - 1:last])
    fact.update(value=value, source={"path": path, "blob_sha": sha, "lines": [first, last], "excerpt": excerpt})
    if agrees(claim, value):
        return {**fact, "status": "verified"}
    return {**fact, "status": "pending", "reason": "A1 reads " + json.dumps(value, ensure_ascii=False)
            + "; the taskbook claims " + json.dumps(claim, ensure_ascii=False)}


def classify(source):
    if source["kind"] == "compare":
        return "truncated" if source["listed"] >= COMPARE_FILE_CAP else "complete"
    if source["kind"] == "commits":
        return "complete" if source["listed"] == source["total"] else "truncated"
    if source["kind"] == "tree":
        return "truncated" if source["truncated"] else "complete"
    raise ValueError("unknown source kind: " + source["kind"])


def coverage(compare, lock):
    span = {"base": compare["base_commit"], "head": compare["head_commit"]}
    tree = lock["migrations_tree"]
    sources = {
        "coverage:compare-commits": {"kind": "commits", **span, "listed": len(compare["commits"]),
                                     "total": compare["total_commits"]},
        "coverage:compare-files": {"kind": "compare", **span, "listed": len(compare["files_changed_summary"]),
                                   "cap": COMPARE_FILE_CAP},
        "coverage:migrations-tree": {"kind": "tree", "commit": lock["a1"], "path": tree["path"], "sha": tree["sha"],
                                     "truncated": tree["truncated"], "listed": len(tree["entries"])},
    }
    entries = []
    for entry_id, source in sources.items():
        entry = {"id": entry_id, "kind": "coverage", "status": "verified", "source": source}
        if classify(source) != "complete":
            entry.update(status="pending", reason=TRUNCATED[source["kind"]])
        entries.append(entry)
    return entries


def build_index(lock, baseline, compare, directory):
    entries = []
    for migration in lock["migrations"]:
        entry = {"id": "migration:" + migration["version"], "kind": "migration", "status": migration["status"]}
        if "path" in migration:
            entry.update(path=migration["path"], file="migrations/" + Path(migration["path"]).name)
        entry.update({key: migration[key] for key in ("blob_sha", "bytes", "sha256", "reason") if key in migration})
        entries.append(entry)
    entries += [{"kind": "capability", **fact} for fact in baseline["facts"]]
    protocols = next((f.get("value") for f in baseline["facts"] if f["id"] == "model_protocols"), None) or []
    for protocol in protocols:
        relative = "provider-recordings/" + protocol + ".json"
        entry = {"id": "provider_recording:" + protocol, "kind": "provider_recording", "owner": "CORE-066"}
        if (directory / relative).is_file():
            entry.update(status="verified", file=relative, sha256=sha256((directory / relative).read_bytes()))
        else:
            entry.update(status="pending", reason="no recorded " + protocol + " provider exchange is committed; "
                         "CORE-066 records provider oracles in its domain")
        entries.append(entry)
    entries += coverage(compare, lock)
    summary = {}
    for entry in entries:
        counts = summary.setdefault(entry["kind"], {"verified": 0, "pending": 0})
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    return {"format": 1, "repository": lock["repository"], "a0": lock["a0"], "a1": lock["a1"],
            "summary": summary, "entries": entries}


def problem(entry, rule, detail):
    return {"entry": entry, "rule": rule, "detail": detail}


def migration_evidence(entry, directory):
    path = directory / entry["file"]
    if not path.is_file():
        return [problem(entry["id"], "file", "committed bytes are missing: " + entry["file"])]
    actual = hashes(path.read_bytes())
    return [problem(entry["id"], key, f"committed bytes give {actual[key]}, the lock says {entry[key]}")
            for key in ("bytes", "sha256", "blob_sha") if actual[key] != entry[key]]


def capability_evidence(entry, directory):
    spec = FACTS.get(entry["id"])
    if spec is None:
        return [problem(entry["id"], "evidence", "no reader can verify this fact")]
    value, _ = spec[2](entry["source"].get("excerpt", ""))
    found = []
    if value != entry.get("value"):
        found.append(problem(entry["id"], "excerpt", "the recorded excerpt does not read as the recorded value"))
    if not agrees(entry.get("claim"), entry.get("value")):
        found.append(problem(entry["id"], "claim", "the value does not meet the claim"))
    return found


def recording_evidence(entry, directory):
    path = directory / entry["file"] if entry.get("file") else None
    if path is None or not path.is_file():
        return [problem(entry["id"], "missing_evidence", "a complete provider recording needs its committed file; "
                        "list a missing one as pending")]
    if sha256(path.read_bytes()) != entry.get("sha256"):
        return [problem(entry["id"], "sha256", "recording bytes changed")]
    return []


def coverage_evidence(entry, directory):
    state = classify(entry["source"])
    return [] if state == "complete" else [problem(entry["id"], state, TRUNCATED[entry["source"]["kind"]])]


EVIDENCE = {"migration": migration_evidence, "capability": capability_evidence,
            "provider_recording": recording_evidence, "coverage": coverage_evidence}


def check_index(index, directory):
    """Every entry: unique, never retired, pending with a reason or verified by its evidence."""
    found, seen = [], set()
    for entry in index["entries"]:
        entry_id = entry["id"]
        if entry_id in seen:
            found.append(problem(entry_id, "duplicate", "one entry per id"))
        seen.add(entry_id)
        value = entry.get("value")
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, (str, int)) and (entry_id, item) in RETIRED:
                found.append(problem(entry_id, "retired", RETIRED[(entry_id, item)]))
        if entry["status"] == "pending":
            if not entry.get("reason"):
                found.append(problem(entry_id, "reason", "a pending entry names why"))
            if entry["kind"] == "migration" and entry.get("file") and (directory / entry["file"]).exists():
                found.append(problem(entry_id, "file", "a pending migration has committed bytes"))
        elif entry["status"] == "verified":
            found += EVIDENCE[entry["kind"]](entry, directory)
        else:
            found.append(problem(entry_id, "status", "status is verified or pending"))
    return found


def check_lock(lock, directory):
    """Pins, the A1 listing, the revision chain and DDL locations recomputed from bytes."""
    found = []
    if (lock["repository"], lock["a0"], lock["a1"]) != (REPOSITORY, A0, A1):
        found.append(problem("lock", "pin", "the lock is not pinned to A0 and A1 of " + REPOSITORY))
    if [m["version"] for m in lock["migrations"]] != VERSIONS:
        found.append(problem("lock", "versions", "the lock lists 0157 through 0171 once each"))
    tree = lock["migrations_tree"]
    if tree_sha(tree["entries"]) != tree["sha"]:
        found.append(problem("lock", "tree", "the listing does not hash to the recorded tree"))
    listed = {line.split("\t", 1)[1]: line.split()[2] for line in tree["entries"]}
    later = sorted(name for name in listed if name[:4].isdigit() and name[:4] > VERSIONS[-1])
    if later:
        found.append(problem("lock", "head", "migrations after 0171 at A1: " + ", ".join(later)))
    previous = f"{int(VERSIONS[0]) - 1:04d}"
    for migration in lock["migrations"]:
        entry = "migration:" + migration["version"]
        if migration["status"] == "verified":
            name = Path(migration["path"]).name
            if listed.get(name) != migration["blob_sha"]:
                found.append(problem(entry, "tree", "the blob is not the one the A1 listing names"))
            if (migration["down_revision"], migration["revision"]) != (previous, migration["version"]):
                found.append(problem(entry, "chain", "revision does not follow " + previous))
            path = directory / "migrations" / name
            if path.is_file():
                try:
                    facts = ddl(path.read_bytes())
                except (SyntaxError, UnicodeDecodeError) as error:
                    found.append(problem(entry, "ddl", "committed bytes do not parse: " + str(error)))
                    facts = {}
                found += [problem(entry, "ddl", key + " differs from the committed bytes")
                          for key in ("revision", "down_revision", "summary", "definitions", "statements")
                          if facts and facts[key] != migration[key]]
        previous = migration["version"]
    return found


def semantic_map(lock, migration_map):
    taskbook = {m["version"]: m for m in migration_map}
    rows = []
    for migration in lock["migrations"]:
        source = taskbook[migration["version"]]
        owner, rebuildable = OWNERS[migration["version"]]
        row = {"version": migration["version"], "file": source["filename"], "status": migration["status"],
               "semantics": source["semantics"], "cards": source["cards"], "data_owner": owner,
               "rebuildable": list(rebuildable), "rollback": source["rollback"],
               "failure_acceptance": source["failure_acceptance"]}
        if migration["status"] == "verified":
            row.update(blob_sha=migration["blob_sha"], upstream_summary=migration["summary"],
                       ddl_lines={d["name"]: d["lines"] for d in migration["definitions"]
                                  if d["name"] in ("upgrade", "downgrade")})
        else:
            row["reason"] = migration["reason"]
        rows.append(row)
    return {"format": 1, "repository": lock["repository"], "a1": lock["a1"],
            "numbering": "upstream Alembic revisions and the Rust schema reader (63) are separate sequences; "
                         "rows join them by semantics, never by number",
            "rebuildable_means": REBUILDABLE_MEANS, "migrations": rows}


def check_semantic_map(committed, lock, migration_map, directory):
    expected = semantic_map(lock, migration_map)
    found = [] if committed == expected else [
        problem("semantic-map", "semantic_map", "the committed map differs from its regeneration")]
    for row, migration in zip(expected["migrations"], lock["migrations"]):
        entry = "migration:" + row["version"]
        if row["data_owner"] not in row["cards"]:
            found.append(problem(entry, "owner", "the data owner is not one of the migration's cards"))
        if migration["status"] != "verified":
            continue
        if row["file"] != Path(migration["path"]).name:
            found.append(problem(entry, "file_name", "the taskbook names a different file than A1"))
        path = directory / "migrations" / Path(migration["path"]).name
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        absent = [name for name in row["rebuildable"] if name not in text]
        if absent:
            found.append(problem(entry, "rebuildable", "not in the migration's bytes: " + ", ".join(absent)))
    return found


def coverage_report(root, lock, baseline, index):
    reads = [{"path": m["path"], "blob_sha": m["blob_sha"], "scope": "full file"}
             for m in lock["migrations"] if m["status"] == "verified"]
    reads += [{"path": f["source"]["path"], "blob_sha": f["source"]["blob_sha"],
               "scope": "lines {}-{} of the blob".format(*f["source"]["lines"])}
              for f in baseline["facts"] if "lines" in f["source"]]
    return {"format": 1, "compare_input": {"path": COMPARE, "sha256": sha256((root / COMPARE).read_bytes())},
            "entries": [e for e in index["entries"] if e["kind"] == "coverage"], "upstream_reads": reads}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def check(root=ROOT):
    root = Path(root)
    directory = root / ORACLES
    lock = read_json(root / LOCK)
    baseline = read_json(directory / "feature-parity-baseline.json")
    committed_map = read_json(directory / "migration-semantic-map.json")
    index = build_index(lock, baseline, read_json(root / COMPARE), directory)
    problems = check_lock(lock, directory)
    problems += check_semantic_map(committed_map, lock, read_json(root / MIGRATION_MAP), directory)
    problems += check_index(index, directory)
    if (baseline["repository"], baseline["commit"]) != (REPOSITORY, A1):
        problems.append(problem("feature-parity-baseline", "pin", "facts are not read at A1 of " + REPOSITORY))
    return {"lock": lock, "baseline": baseline, "semantic_map": committed_map, "index": index,
            "coverage": coverage_report(root, lock, baseline, index), "problems": problems}


def gh(path):
    result = subprocess.run(["gh", "api", path], capture_output=True)
    if result.returncode:
        raise LookupError(result.stderr.decode("utf-8", errors="replace").strip() or "gh api failed")
    return json.loads(result.stdout)


def verified_bytes(content, sha):
    data = base64.b64decode(content)
    if blob_sha(data) != sha:
        raise LookupError("bytes do not hash to blob " + sha)
    return data


def tree_at(sha):
    tree = gh(f"repos/{REPOSITORY}/git/trees/{sha}")
    if tree["truncated"]:
        raise SystemExit("tree listing truncated: " + sha)
    return tree


def fetch(root=ROOT):
    root = Path(root)
    commits = {sha: gh(f"repos/{REPOSITORY}/commits/{sha}") for sha in (A0, A1)}
    if any(commit["sha"] != sha for sha, commit in commits.items()):
        raise SystemExit("A0 or A1 is not an upstream commit")
    span = gh(f"repos/{REPOSITORY}/compare/{A0}...{A1}")
    taskbook_compare = read_json(root / COMPARE)
    live = {"ahead_by": span["ahead_by"], "files_listed": len(span["files"])}
    if live != {"ahead_by": taskbook_compare["ahead_by"], "files_listed": len(taskbook_compare["files_changed_summary"])}:
        raise SystemExit("live compare differs from the taskbook compare: " + json.dumps(live))
    tree = tree_at(commits[A1]["commit"]["tree"]["sha"])
    a1_tree = tree["sha"]
    for part in MIGRATIONS_DIR.split("/"):
        tree = tree_at(next(e["sha"] for e in tree["tree"] if e["path"] == part and e["type"] == "tree"))
    directory = root / ORACLES / "migrations"
    directory.mkdir(parents=True, exist_ok=True)
    migrations = []
    for version in VERSIONS:
        matches = [e for e in tree["tree"] if e["path"].startswith(version + "_")]
        if len(matches) != 1:
            migrations.append({"version": version, "status": "pending",
                               "reason": f"{len(matches)} files named {version}_* at A1"})
            continue
        path = MIGRATIONS_DIR + "/" + matches[0]["path"]
        try:
            blob = gh(f"repos/{REPOSITORY}/git/blobs/{matches[0]['sha']}")
            data = verified_bytes(blob["content"], matches[0]["sha"])
        except LookupError as error:
            migrations.append({"version": version, "path": path, "status": "pending",
                               "reason": "fetch failed: " + str(error)})
            continue
        (directory / matches[0]["path"]).write_bytes(data)
        migrations.append({"version": version, "path": path, "status": "verified", **hashes(data), **ddl(data)})
    lock = {"format": 1, "repository": REPOSITORY, "a0": A0, "a1": A1, "a1_tree": a1_tree,
            "compare": {**live, "verified": "GitHub compare API A0...A1 equals the taskbook compare"},
            "migrations_tree": {"path": MIGRATIONS_DIR, "sha": tree["sha"], "truncated": tree["truncated"],
                                "entries": [f"{e['mode']} {e['type']} {e['sha']}\t{e['path']}" for e in tree["tree"]]},
            "migrations": migrations}
    write_json(root / LOCK, lock)
    facts = []
    for fact_id, (path, claim, _) in FACTS.items():
        try:
            content = gh(f"repos/{REPOSITORY}/contents/{path}?ref={A1}")
            text = verified_bytes(content["content"], content["sha"]).decode("utf-8")
        except LookupError as error:
            facts.append({"id": fact_id, **({} if claim is None else {"claim": claim}), "status": "pending",
                          "reason": "fetch failed: " + str(error), "source": {"path": path}})
            continue
        facts.append(read_fact(fact_id, path, content["sha"], text))
    write_json(root / ORACLES / "feature-parity-baseline.json",
               {"format": 1, "repository": REPOSITORY, "commit": A1, "facts": facts})
    write_json(root / ORACLES / "migration-semantic-map.json", semantic_map(lock, read_json(root / MIGRATION_MAP)))


def main():
    if sys.argv[1:] == ["fetch"]:
        fetch()
        return 0
    if sys.argv[1:] == ["check"]:
        problems = check()["problems"]
        print(json.dumps(problems, indent=2, ensure_ascii=False))
        return 1 if problems else 0
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
