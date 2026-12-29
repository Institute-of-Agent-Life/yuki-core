"""Tool 42 declaration probes. A syntactically valid field need not authorize an operation."""
from copy import deepcopy
import hashlib
import json
import os
import subprocess


# Sorted tools/*/{field,nested} IDs in main/audit/source-map.json, one per line.
INVENTORY = "36db2b46f16de3d0aba7a01bfdb27e4a71b3c9babc3d526400200a1d98c9f7ef"


def example(node, root, focus=()):
    if "$ref" in node:
        return example(root["$defs"][node["$ref"].split("/")[-1]], root, focus)
    if "const" in node:
        return node["const"]
    if "enum" in node:
        return node["enum"][0]
    for union in ("oneOf", "anyOf"):
        if union in node and "properties" not in node:
            branch = focus[1] if focus else 0
            return example(node[union][branch], root, focus[2:])
    kind = node["type"]
    if isinstance(kind, list):
        kind = kind[0]
    if kind == "object":
        props = node.get("properties", {})
        keys = list(node.get("required", []))
        if focus and focus[1] not in keys:
            keys.append(focus[1])
        if not keys and (node.get("minProperties") or "oneOf" in node):
            keys.append(next(iter(props)))
        return {key: example(props[key], root, focus[2:] if focus and key == focus[1] else ())
                for key in keys}
    if kind == "array":
        return [example(node["items"], root, focus[1:]) for _ in range(max(1, node.get("minItems", 0)))]
    if kind == "string":
        if node.get("format") == "uuid":
            return "00000000-0000-4000-8000-000000000001"
        if node.get("format") == "date-time":
            return "2026-12-28T08:00:00Z"
        return "1" * max(1, node.get("minLength", 0))
    if kind in ("integer", "number"):
        return node.get("minimum", 1)
    if kind == "boolean":
        return True
    raise ValueError(node)


def fields(schema, node, path=(), pointer=(), declared=()):
    if "$ref" in node:
        name = node["$ref"].split("/")[-1]
        yield from fields(schema, schema["$defs"][name], path, pointer, ("$defs", name))
    if "items" in node:
        yield from fields(schema, node["items"], path + ("items",), pointer + (0,), declared + ("items",))
    for union in ("oneOf", "anyOf"):
        for i, child in enumerate(node.get(union, [])):
            yield from fields(schema, child, path + (union, i), pointer, declared + (union, i))
    for key, child in node.get("properties", {}).items():
        step = ("properties", key)
        route = declared + step
        name = "nested/" + "/".join(map(str, route)) if declared else "field/" + key
        yield name, path + step, pointer + (key,), child, node
        yield from fields(schema, child, path + step, pointer + (key,), route)


def witness(schema, path, pointer, field, parent):
    valid = example(schema, schema, path)
    bad = {}
    key = pointer[-1]

    def container(reason):
        node = bad[reason] = deepcopy(valid)
        for step in pointer[:-1]:
            node = node[step]
        return node

    container("type")[key] = None if "null" not in (field.get("type") or []) else []
    if key in parent.get("required", []):
        del container("required")[key]
    if parent.get("additionalProperties") is False:
        container("extra")["unknown_field"] = 1
    if parent.get("maxProperties") == 1 or ("oneOf" in parent and "properties" in parent):
        other = next(n for n in parent["properties"] if n != key)
        container("exclusive")[other] = example(parent["properties"][other], schema)
    if "minimum" in field:
        container("below")[key] = field["minimum"] - 1
    if "maximum" in field:
        container("above")[key] = field["maximum"] + 1
    if field.get("minLength"):
        container("empty")[key] = ""
    if field.get("minItems"):
        container("short")[key] = []
    if "enum" in field:
        container("enum")[key] = "not-in-declaration"
    if "pattern" in field:
        container("pattern")[key] = "abc"
    return {"input": valid, "invalid": bad, "pointer": pointer}


def verify(ctx, contract):
    cases = {}
    for tool in contract["tools"]:
        schema, name = tool["parameters"], tool["name"]
        group = cases[name] = {}
        for route, path, pointer, field, parent in fields(schema, schema):
            key = f"tools/{name}/{route}"
            # A shared definition can be reached through several different arrays.
            group[key + ":" + "/".join(map(str, pointer))] = witness(schema, path, pointer, field, parent)
    keys = {key.split(":")[0] for group in cases.values() for key in group}
    digest = hashlib.sha256("".join(key + "\n" for key in sorted(keys)).encode()).hexdigest()
    ctx.equal("contract fields match all 169 top-level and 72 nested main paths", digest, INVENTORY)
    directory = ctx.working / "contract-fields"
    directory.mkdir()
    (directory / "cases.json").write_text(json.dumps(cases))
    binary = (ctx.output / "rust-test-executable.txt").read_text().strip()
    result = subprocess.run([binary, "--exact", "--ignored", "--nocapture",
                             "tools::contract::contract_field_witnesses"],
                            env={**os.environ, "YUKI_FIELD_CASES": str(directory)},
                            capture_output=True, timeout=90)
    if result.returncode or b"1 passed" not in result.stdout:
        raise RuntimeError((result.stderr + result.stdout).decode(errors="replace")[:1200])
    parsing = json.loads((directory / "parsing.json").read_bytes())
    expected = {key for group in cases.values() for key in group}
    ctx.equal("every field witness reaches the compiled Rust parser", sorted(parsing), sorted(expected))
    ctx.write("tool-definition-delta.json", {"version": 42, "inventory_sha256": digest,
              "declarations": cases, "parsing": parsing, "dispatched": False})
