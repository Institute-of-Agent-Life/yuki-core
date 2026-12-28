"""Inspect separately recorded Yuki test cases, consumer checks and script effects."""
import argparse
import hashlib
import json
from pathlib import Path

from inventory import read
from runtime_paths import PHASES, check_source, inflate, observe, require, tables, timeline

ROOT = Path(__file__).resolve().parent


def check_calls(test, ordinal, streams, symbols, stacks):
    """Check for the consumer in its own call phase, never in another test or fixture."""
    required = {
        "T0003": {"PluginLoader.load", "EchoPlugin.register", "EchoPlugin.start", "EchoPlugin.stop",
                  "PluginLoader.unload"},
        "T0004": {"EchoPlugin._effective_config", "EchoPlugin._echo", "EchoPlugin._on_reply_sent"},
        "T2033": {"_wire_units"},
        "T2034": {"_latest"},
        "T2028": {"WorkSession.execution_evidence", "WorkRepository.effect_window",
                  "WorkRepository._read_effect_evidence", "_review", "_r6",
                  "GeminiProvider._build_payload" if ordinal == 1 else "OpenAIResponsesProvider._build_payload"},
        "T1317": {"register_health_routes.<locals>.healthz", "register_health_routes.<locals>.livez"},
        "T1609": {"enable_snowluma", "disable_snowluma", "_render_snowluma_config"},
        "T2541": {"enable_snowluma"},
        "T2569": {"migrate_platform_credentials"},
        "T3020": {"check_environment", "_manager"},
        "T3021": {"check_environment", "_manager"},
        "T3819": {"normalize_model_profile_document"},
    }.get(test, set())
    if test.startswith("probe/T2940"):
        required = {"load_http_environment"}
    elif test.startswith("probe/T3818"):
        required = {"load_model_profile_catalog", "parse_model_profile_catalog", "normalize_model_profile_document"}
    elif test.startswith("probe/T2408") and test.endswith("-enabled"):
        required = {"_render_snowluma_config", "_snowluma_reconnect_interval_ms"}
    if required:
        names = {symbols[stacks[i][1]][2] for proc in streams for i in set(proc["parts"][1])}
        require(required <= names, (test, ordinal, sorted(required - names)))


def check_effects(key, item, report):
    test = item["test"]
    result = item.get("compose")
    script = item.get("script")
    require((result is not None) == (test in {"T2406", "T2407", "T2408", "T2409", "T2940"}), key)
    require((script is not None) == (test in {"T3794", "T3799", "T3802"}), key)
    if test == "T0005":
        require(item["imports"] == ["__future__", "pydantic", "typing", "yuki_plugin_sdk"], key)
    if test == "T0006":
        require(item["permissions"] == ["tool.register", "command.register", "event.subscribe",
                "prompt.context.register", "plugin.config.read", "plugin.config.write", "storage.private"], key)
    if test == "T2033":
        require(item["label"] == ("Gemini", "Responses")[item["ordinal"]-1] and
                f"T2028-{item['ordinal']}" in item["supporting"], key)
    if test in {"T2406", "T2408"}:
        default = report["consumers"][key+"-default"]
        require(not default["render_requested"] and
                "chown -R 10001:10001 /app/webui-config" in default["shell_actions"] and
                default["shell_actions"][-1].endswith(" yuki-bot"), key)
    if test == "T2407":
        require(result["code"] == 1 and result["profile_flag"] and result["image_error"] and result["snowluma_error"], key)
    elif result:
        require(result["code"] == 0 and result["host_gateway"] and result["webui_writable"], key)
        if test == "T2940":
            row = report["consumers"][key]
            name, source = map(int, item["coordinate"].split(","))
            axes = report["axis_order"][test]
            require(result["name"] == axes["name"][name-1] and result["source"] == axes["source"][source-1], key)
            value = ["file-value", "shell-value", "file-lower", ""][source-1]
            require(result["excluded"] and result["upper"] == result["lower"] == value, key)
            require(row["after_compose"] == {"upper": value, "lower": value} and row["direct"] ==
                    {"upper": "shell-upper" if source == 3 else value, "lower": None}, key)
        else:
            require(result["local"] == (item["ordinal"] == 2), key)
        if test == "T2406":
            require(result["services"] == ["bot", "manager"] and not result["profiles_gate"], key)
        if test == "T2408":
            require(result["shared_data"] and result["runtime_shared"] and result["runtime_reader_read_only"]
                    and not result["runtime_writer_read_only"] and not result["profiles_gate"]
                    and result["profile_control"]["profiles_gate"], key)
            control = report["consumers"][key+"-enabled"]
            require(control["render_requested"] and result["profiles"] == "" and result["profile_flag"]
                    and result["profile_control"]["profiles"] == "snowluma"
                    and "yuki render-snowluma-config --output " + result["config"] in control["shell_actions"], key)
            require(control["unique"] and control["other_unchanged"] and control["mode"] == "0600"
                    and control["invalid_preserved"] and control["reconnect_ms"] == 1000, key)
        if test == "T2409":
            expected = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "5"}}
            require(result["log"] == dict.fromkeys(("manager", "bot", "snowluma"), expected), key)
    if test == "T3794":
        cmd = script["actions"]
        require(script["arch"] == ("amd64", "x86_64", "arm64", "aarch64")[item["ordinal"]-1], key)
        platform = "linux/amd64" if script["arch"] in ("amd64", "x86_64") else "linux/arm64"
        pulls = [c for c in cmd if c[0] == "pull"]
        require(script["emulated"] and script["code"] == 0 and script["before_override"] and script["lines"]
                and [c[c.index("--platform")+1] for c in pulls] == [platform]*2, key)
        require(len([c for c in cmd if c[:2] == ["volume", "inspect"]]) == 6 and
                "platforms-migrate" in cmd[-4] and "0:0" in cmd[-4] and cmd[-3][:2] == ["compose", "up"]
                and cmd[-2][-1] == "GET /livez" and cmd[-1][-1] == "environment-check"
                and "10001:10001" in cmd[-1] and not any("desktop-pair" in c for c in cmd), key)
    elif script:
        if test == "T3802":
            require(script["argc"] == item["ordinal"] - 1 and "usage" in script["trace"], key)
        else:
            require(script["stop_reason"] == "yes_required" and "fail" in script["trace"], key)
        require(script["code"] == (1 if test == "T3799" else 2) and script["trace"][-1] == "exit"
                and "docker" not in script["trace"] and "mkdir" not in script["trace"], key)
    if test == "T3818":
        for name in item["consumers"]:
            facts = report["consumers"][name]
            require(set(facts["valid"]) == {"chat_agent", "plugin_agent_session", "memory_dream",
                                            "memory_self_reflection"} and facts["empty_fallbacks_omitted"]
                    and facts["dropped"] == ["conversation_compaction", "memory_extraction", "utility_structured"],
                    name)


def check(objects=None):
    report = read("runtime-36")
    raw = read("runtime-follow-paths")
    base = read("runtime-397")
    tests = {row["id"]: row for row in read("upstream-tests")["rows"]}
    source = read("upstream-sources")
    require(source["commit"] == base["commit"] == report["commit"] == raw["commit"], "follow-up commit")
    require(all(source["files"].get(f) == oid for f, oid in report["sources"].items()), "follow-up source")
    expected = {f"{t}-{v['ordinal']}": v for t, r in base["items"].items()
                for v in r["variants"] if "boundary" in v}
    records = report["items"]
    proof = report["evidence"]
    require(len(expected) == 36 and expected.keys() == records.keys() and len(report["groups"]) == 13, "36 nodes")
    require(len(proof["nodes"]) == 74 and len(report["consumers"]) == 24 and len(proof["definitions"]) == 40,
            "independent checks")
    require(proof["definitions"].keys() & base["items"].keys() == report["groups"].keys(), "13 repeated tests")
    for t, definition in proof["definitions"].items():
        require(definition == {k: tests[t][k] for k in ("test", "file", "span", "owner", "case")}, t)
    digests = {v["digest"] for v in proof["nodes"].values()}
    require(len(digests) == 74 and all(len(d) == 64 for d in digests), "node identity")
    referenced, controls = set(records), set()
    page = (ROOT / "runtime-36.md").read_text(encoding="utf-8")
    for key, item in records.items():
        name = item["test"]
        row = tests[name]
        require(key == f"{name}-{item['ordinal']}" and item["node_digest"] == expected[key]["node_digest"]
                == proof["nodes"][key]["digest"] and item["coordinate"] == expected[key]["coordinate"]
                and (item["case"], item["owner"]) == (row["case"], row["owner"]), key)
        anchor = f'id="{key.lower()}"'
        line = next((line for line in page.splitlines() if anchor in line), "")
        require(item["label"] in line and item["outcome"] in line and
                base["items"][name]["condition"] == report["groups"][name]["condition"], key)
        require({x.split("-")[0] for x in item["supporting"]} == set(report["groups"][name]["support"]), key)
        referenced.update(item["supporting"])
        controls.update(item["consumers"])
        check_effects(key, item, report)
    require(referenced == proof["nodes"].keys() and controls == report["consumers"].keys(), "unlinked results")
    wake = report["wake"]
    require(wake["source_revision"] == report["commit"] and wake["all_scenarios_passed"] and
            len(set(wake["scenarios_passed"])) == len(wake["scenarios_passed"]) == 141 and not wake["scenarios_failed"] and not wake["scenarios_missing"]
            and all(kind+":review:R2b_raw_http_equal_offline" in wake["scenarios_passed"]
                    for kind in ["gemini", "responses"]), "wake report")
    symbols, stacks = tables(raw)
    for i, (parent, sym, line, gap) in enumerate(stacks[1:], 1):
        require(0 <= parent < i and 0 < sym < len(symbols) and line >= 0 and gap >= 0, i)
    if objects:
        check_source(objects, symbols, stacks)
        contents = dict(objects(sorted(report["sources"])))
        for group in report["groups"].values():
            for link in group["references"]:
                path, span = link.split("#L")
                start, end = map(int, span.split("-L"))
                require(1 <= start <= end <= len(contents[path].splitlines()), link)
        for key, item in records.items():
            if item["test"] in ("T3799", "T3802"):
                path = "install.sh" if item["test"] == "T3799" else "deploy/snowluma.sh"
                require(hashlib.sha256(contents[path]).hexdigest() == item["script"]["script_sha256"], key)
    require(raw["runs"].keys() == proof["definitions"].keys() | {"probe/"+k for k in controls}, "trace keys")
    metrics = {"all": 0, "pytest": 0, "opened": 0}
    visited = set()
    for t, body in raw["runs"].items():
        for ordinal, streams in enumerate(inflate(body), 1):
            require(streams and all(p["complete"] for p in streams), t)
            check_calls(t, ordinal, streams, symbols, stacks)
            count = sum(len(seq) for p in streams for seq in p["parts"])
            metrics["all"] += count
            if t.startswith("probe/"):
                require(count or streams[0]["launches"], t)
                continue
            metrics["pytest"] += count
            key = f"{t}-{ordinal}"
            visited.add(key)
            result = proof["nodes"][key]
            observed, _ = observe(streams, symbols, stacks, tests[t])
            metrics["opened"] += observed["open_ends"]
            require(observed == result["observed"] and observed["test_entered"]
                    and result["pytest"] == ["passed"]*3, key)
    require(metrics == proof["events"] and visited == referenced, "follow-up event counts")
    print("OK · 36 direct + 38 related upstream cases · 24 consumer checks · 141 wake judgments")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test", nargs="?", help="one of the 13 original T numbers")
    parser.add_argument("--variant", type=int, help="1-based pytest ordinal")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--facts", action="store_true")
    parser.add_argument("--contains", default="")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--events", action="store_true")
    mode.add_argument("--paths", action="store_true")
    args = parser.parse_args()
    if args.check:
        check()
    if not args.test:
        if args.check:
            return
        parser.error("choose a T number or --check")
    report = read("runtime-36")
    test = args.test.upper()
    choices = [(k, v) for k, v in report["items"].items() if v["test"] == test and
               (args.variant is None or v["ordinal"] == args.variant)]
    if not choices:
        parser.error("unknown follow-up case or variant")
    print(report["groups"][test]["steps"])
    selected = {}
    for key, item in choices:
        print(key, item["owner"], item["case"], item["label"], item["outcome"])
        selected[key] = ("original", test, item["ordinal"])
        for part in item["supporting"]:
            name, n = part.split("-")
            selected[part] = ("related", name, int(n))
        for name in item["consumers"]:
            selected["probe/"+name] = ("consumer", "probe/"+name, 1)
        if args.facts:
            print(json.dumps(item, ensure_ascii=False, indent=2))
            for name in item["consumers"]:
                print(name, json.dumps(report["consumers"][name], ensure_ascii=False))
    if args.events or args.paths:
        raw = read("runtime-follow-paths")
        syms, stacks = tables(raw)
        for key, (kind, name, number) in selected.items():
            for proc in inflate(raw["runs"][name])[number-1]:
                for phase, label in enumerate(PHASES):
                    for text in timeline(proc, phase, syms, stacks, args.events):
                        if args.contains.casefold() in text.casefold():
                            print(kind, key, "p"+str(proc["process"]), label, text)


if __name__ == "__main__":
    main()
