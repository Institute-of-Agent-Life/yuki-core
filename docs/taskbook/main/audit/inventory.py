"""Derive the active acceptance ledger from the main snapshot, independent of a candidate."""
import ast
import math
import re
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def read(name):
    return json.loads((HERE / (name + ".json")).read_text(encoding="utf-8"))


def param_dimensions(row):
    # A literal list gives the source dimension, not a pytest collection result.
    dims = []
    for text in row["decorators"]:
        node = ast.parse(text, mode="eval").body
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "parametrize":
            values = node.args[1] if len(node.args) > 1 else None
            dims.append(len(values.elts) if isinstance(values, (ast.List, ast.Tuple))
                        and not any(isinstance(x, ast.Starred) for x in values.elts) else None)
    return dims


def choices(schema, path=""):
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "enum":
                for item in value:
                    yield path + "/" + str(item)
            elif key == "const":
                yield path + "/" + str(value)
            else:
                yield from choices(value, path + "/" + key)
    elif isinstance(schema, list):
        for n, value in enumerate(schema):
            yield from choices(value, path + "/" + str(n))


def nested_fields(schema, path=()):
    """Index nested object properties by JSON Schema path, including array, union and $defs nodes."""
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "properties" and path:
                for name in value:
                    yield "/".join((*path, key, name))
            yield from nested_fields(value, (*path, key))
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            yield from nested_fields(value, (*path, str(index)))


def required():
    cards = read("execution-cards")
    cases = {x["id"]: x for x in read("e2e-matrix")}
    pub = read("public-coverage")
    result = {}

    def add(key, owner, case=None, state="passed", **extra):
        if key in result or owner not in cards or (case and case not in cases):
            raise ValueError((key, owner, case))
        result[key] = dict(owner=owner, case=case, expected=state, **extra)

    for k in cards:
        add(k, k)
    for k, case in cases.items():
        add(k, case["lead"], k)
    for x in pub["flows"]:
        add(x["id"], x["lead"], x["primary_case"])
    for x in read("legacy-review"):
        add("legacy/" + x["id"], x["owner"], state="reviewed")
    for v in read("alembic-chain"):
        add("migration/" + v, "CORE-062", "E69" if v >= "0182" else "E12")
    api = read("api-operations")
    for item in api["operations"] + api["additional_surfaces"]:
        for path in [item["path"], *item.get("aliases", [])]:
            add(item["method"] + " " + path, item["owner"], item.get("case") or item["scenario"])
    for service, schemas in api["schemas"].items():
        for name in schemas:
            add(f"schema/{service}/{name}", "EXT-078", "E22")
    interfaces = read("release-interfaces")
    for cmd, item in interfaces["commands"].items():
        if item["leaf"]:
            add("cli/" + cmd, item["owner"], "E61")
        for arg in item["arguments"]:
            key = "arg/" + cmd + "/" + (",".join(arg["flags"]) or arg["name"])
            add(key, item["owner"], "E61")
            for opt in arg["choices"]:
                add(key + "/" + str(opt), item["owner"], "E61")
    for key, entry in interfaces["settings"].items():
        add("env/" + key, entry["owner"], "E62",
            "retirement_verified" if "TAVILY" in key else "passed")
    for group, owner, case in (
        ("tools", "CORE-063", "E67"), ("config", "EXT-039", "E64"),
        ("chat", "EXT-039", "E63"), ("chat_aliases", "EXT-039", "E63"),
        ("sdk", "CORE-074", "E65"), ("sdk_export", "EXT-047", "E65"),
        ("sdk_global", "CORE-074", "E65"), ("features", "CORE-074", "E65"),
        ("permissions", "EXT-047", "E65"), ("events", "EXT-047", "E65"),
        ("deploy", "EXT-040", "E66"), ("release_assets", "EXT-082", "E66"),
        ("empty_dirs", "EXT-040", "E66"), ("handbook", "EXT-082", "E79"),
    ):
        for key in pub[group]:
            entry = pub[group][key] if isinstance(pub[group], dict) else {}
            card = entry.get("owner", owner) if isinstance(entry, dict) else owner
            if group == "chat_aliases":
                card = pub["chat"][pub["alias_targets"][key]]["owner"]
            prefix = group + "/" + key.lstrip("/")
            add(prefix, card, case, "retirement_verified" if key == "web.tavily_api_key" else "passed")
            if group == "config":
                for alias in entry["aliases"]:
                    add("config_alias/" + key + "/" + alias, card, case)
                for value in entry["choices"]:
                    add("config_choice/" + key + "/" + str(value), card, case,
                        "retirement_verified" if str(value).lower() == "tavily" else "passed")
            if group == "tools":
                args = entry["declaration"]["parameters"]
                for field in args.get("properties", {}):
                    add(prefix + "/field/" + field, card, case)
                for field in nested_fields(args):
                    add(prefix + "/nested/" + field, card, case)
                for opt in choices(args):
                    add(prefix + opt, card, case)
    for key in pub["config_changes"]["removed"]:
        add("removed_config/" + key, "EXT-080" if key.startswith("conversation.") else "EXT-060",
            "E80" if key.startswith("conversation.") else "E69", "retirement_verified")
    for key, item in read("supplemental-inputs").items():
        add(key, item["owner"], item["case"])
    roles = {"regression": "passed", "divergent": "retirement_verified", "mixed": "branches_verified",
             "historical": "historical", "probe": "observed"}
    observed = read("runtime-397")["items"]
    collected = read("collected-nodes")
    for row in read("upstream-tests")["rows"]:
        dims = param_dimensions(row)
        ref = observed.get(row["id"])
        nodes = collected["nodes"][row["id"]]
        extra = {"reference_nodes": nodes}
        if row["id"] in collected["native"]:
            extra["native_agent"] = collected["native"][row["id"]]
        if ref:
            if set(nodes) != {v["node_digest"] for v in ref["variants"]}:
                raise ValueError("runtime reference changed " + row["id"])
            extra["trace_prior"] = ref["previous"]
        add(row["id"], row["owner"], row["case"], roles[row["role"]], dimensions=dims,
            minimum_variants=max(len(nodes), math.prod(dims) if None not in dims else 1), **extra)
    return result
