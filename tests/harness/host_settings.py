"""Upstream's environment variables through the real binary: a set variable replaces yuki.toml's value, a refusal
and a notice name the variable and never its value, and no variable leaves the file alone."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from uuid import uuid4

from tests.harness.install_image import fetch
from tests.harness.service import Service

CANARY = "private-canary"
REFUSED = {"APP_HOST": CANARY + ".example", "APP_PORT": "65536", "DATABASE_URL": f"postgresql://{CANARY}/yuki",
           "SOUL_FILE": f"/srv/{CANARY}.md", "PLATFORMS_FILE": f"/srv/{CANARY}.toml", "DEFAULT_TIMEZONE": CANARY,
           "MEMORY_SELF_REFLECTION_TIMEZONE": CANARY, "MEMORY_SELF_REFLECTION_QUIET_SECONDS": "-1",
           "MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS": "0", "CONTEXT_COMPACT_TRIGGER_TOKENS": "0",
           "TOOLING_RESULT_TOKEN_BUDGET": "0", "WEB_SEARCH_MAX_RESULTS": "21", "VISION_MAX_FRAMES_PER_TURN": "0",
           "MAX_QQ_MESSAGE_CHARS": CANARY, "REPLY_HARD_MAX_MESSAGES": "0", "ENABLED_GROUPS": "700," + CANARY,
           "OBSERVE_ENABLED_GROUPS": CANARY, "PLUGIN_SYSTEM_ENABLED": CANARY, "MEMORY_SEMANTIC_ENABLED": CANARY,
           "ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS": "-1", "WATCHDOG_CHECK_INTERVAL_SECONDS": "-1",
           "WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS": "-1", "AUTOMATION_ENABLED": CANARY, "AUTOMATION_POLL_SECONDS": "0",
           "EXECUTION_TRACE_RETENTION_DAYS": "366", "GLOBAL_LLM_CONCURRENCY": "0", "PER_USER_REQUESTS_PER_MINUTE": "0",
           "PER_GROUP_REQUESTS_PER_MINUTE": CANARY, "MAX_INPUT_CHARACTERS": "0",
           "MEMORY_EMBEDDING_PROVIDER": CANARY, "MEMORY_EMBEDDING_WORKER_ENABLED": CANARY,
           "MEMORY_EMBEDDING_MAX_TEXT_CHARACTERS": "15", "MEMORY_EMBEDDING_REQUEST_TIMEOUT_SECONDS": "0",
           "MEMORY_LEXICAL_CANDIDATE_LIMIT": "0", "MEMORY_CONTEXT_LIMIT_PER_ENTITY": "101",
           "MEMORY_HYBRID_LEXICAL_WEIGHT": "-1", "MEMORY_HYBRID_RRF_K": "0", "SELF_MEMORY_ENABLED": CANARY,
           "MEMORY_SELF_REFLECTION_ENABLED": CANARY, "MEMORY_SELF_REFLECTION_TIMEOUT_SECONDS": "0",
           "MEMORY_SELF_REFLECTION_MAX_OUTPUT_TOKENS": "0", "ASR_TIMEOUT_SECONDS": "181", "ASR_GLOBAL_CONCURRENCY": "17",
           "ASR_ENABLED": CANARY, "VISION_MEDIA_DOWNLOAD_TIMEOUT_SECONDS": "0", "VISION_MAX_PREPARED_BYTES": "0",
           "DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS": "-1", "DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS": CANARY,
           "CONVERSATION_AUTO_REPLY_ENABLED": CANARY, "CONVERSATION_AUTONOMOUS_ENABLED": CANARY,
           "CONVERSATION_PROACTIVE_WAKEUP_ENABLED": CANARY, "CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS": "-1",
           "CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS": "-1",
           "CONVERSATION_INTERRUPT_AUTONOMOUS_ON_NEW_MESSAGE": CANARY, "CONVERSATION_HISTORY_AROUND_CONTEXT": "-1",
           "RECENT_HISTORY_TOOL_LIMIT": "0", "CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED": CANARY,
           "AGENT_TOOL_RESULT_MAX_CHARACTERS": "0", "TOOLING_MAX_PARALLEL_CALLS": "0", "TOOLING_RESULT_ITEM_LIMIT": "0",
           "TOOLING_RESULT_ARTIFACT_ENABLED": CANARY, "TOOLING_RESULT_ARTIFACT_RETENTION_SECONDS": "0",
           "COMPUTER_SCREENSHOT_MAX_DIMENSION": "0", "COMPUTER_SCREENSHOT_MAX_PIXELS": CANARY,
           "SUBAGENTS_ENABLED": CANARY, "SUBAGENT_CONCURRENCY": "0", "WEB_TIMEOUT_SECONDS": "0",
           "MAX_OUTPUT_CHARACTERS": "0"}


def kept(ctx, owner, doctor):
    """A Host that ran an added plugin before the switch was off by default, as its store says once it is migrated."""
    with closing(sqlite3.connect(owner.data / "core.sqlite")) as db, db:
        db.execute("INSERT INTO core_meta(key,value) VALUES('setting-kept:PLUGIN_SYSTEM_ENABLED','true')")
    ctx.equal("a deployment that had plugins on goes on with them, until it turns them off",
              ("notices" in doctor()[1], doctor(PLUGIN_SYSTEM_ENABLED="false")[1]["notices"]),
              (False, ["PLUGIN_SYSTEM_ENABLED turns plugin added off"]))
    with closing(sqlite3.connect(owner.data / "core.sqlite")) as db, db:
        db.execute("DELETE FROM core_meta WHERE key LIKE 'setting-kept:%'")


def decided_plugins(ctx, owner, clean):
    """apply-plugins (upstream service.py:797-880): a stopped Host takes the decision, a running one keeps its lock.
    The installer asks before it turns the added plugins on, so all but the last start here has them off."""
    clean = {key: value for key, value in clean.items() if key != "PLUGIN_SYSTEM_ENABLED"}
    file = owner.data / "yuki.toml"
    original = file.read_text(encoding="utf-8")
    table = {"id": "added", "namespace": "someone.added", "program": sys.executable, "args": [], "grants": []}
    file.write_text(original + "\n[[plugins]]\n" + "".join(f"{key}={json.dumps(value)}\n" for key, value in table.items()),
                    encoding="utf-8")

    def decide(**decision):
        body = {"request_id": str(uuid4()),
                "plugins": {"added": {"enabled": False, "permissions": [], "declaration": table, **decision}}}
        done = subprocess.run([*owner.checked_argv(), "apply-plugins"], input=json.dumps(body), capture_output=True,
                              text=True, timeout=30, env=clean)
        return done.returncode, json.loads(done.stdout) if done.stdout else done.stderr

    ctx.equal("a declaration that was not shown is not approved",
              decide(enabled=True, declaration={**table, "args": ["later"]}),
              (0, {"refused": {"plugin": "added", "reason": "changed"}}))
    code, done = decide()
    ctx.equal("a stopped Host's plugin is switched off before its first start", (code, done["changed"]), (0, 1))
    ctx.equal("the same decision again changes nothing", decide()[1]["changed"], 0)
    with owner.running(environment={**clean, "PLUGIN_SYSTEM_ENABLED": "true"}):
        ctx.equal("a running Host holds its directory, and nothing is decided beside it", decide(enabled=True),
                  (0, {"running": True}))
        with closing(sqlite3.connect(f"file:{owner.data / 'core.sqlite'}?mode=ro", uri=True)) as db:
            kept = db.execute("SELECT enabled FROM host_installations WHERE plugin='added'").fetchall()
        ctx.equal("the start keeps the decision", kept, [(0,)])
        ctx.equal("a Host that runs added plugins says so",
                  fetch(owner.address, "/healthz")[1]["plugin_system_enabled"], True)

    def enabled(switch):
        """Whether the next start with this switch has the plugin on, and what the Host says of the switch."""
        with owner.running(environment={**clean, **switch}):
            with closing(sqlite3.connect(f"file:{owner.data / 'core.sqlite'}?mode=ro", uri=True)) as db:
                row, = db.execute("SELECT enabled FROM host_installations WHERE plugin='added'").fetchone()
            return row, fetch(owner.address, "/healthz")[1]["plugin_system_enabled"]

    clean = {name: value for name, value in clean.items() if name != "PLUGIN_SYSTEM_ENABLED"}
    code, done = decide(enabled=True)
    ctx.equal("a plugin is found and approved while the switch is off", (code, done.get("changed")), (0, 1))
    ctx.equal("it does not run while nothing switches added plugins on", enabled({}), (0, False))
    ctx.equal("the start with the switch on runs it", enabled({"PLUGIN_SYSTEM_ENABLED": "true"}), (1, True))
    file.write_text(original, encoding="utf-8")


def scenes(ctx):
    owner = Service(ctx, ctx.working / "host-settings")
    owner.command("init", "--memory-mode", "lexical-only")
    file = owner.data / "yuki.toml"
    clean = {name: value for name, value in os.environ.items() if name.upper() not in REFUSED}

    def doctor(**settings):
        done = subprocess.run([*owner.checked_argv(), "doctor"], env={**clean, **settings}, capture_output=True,
                              text=True, timeout=20)
        return done.returncode, json.loads(done.stdout) if done.stdout else None, done.stderr

    code, report, errors = doctor()
    ctx.equal("without upstream's variables nothing is refused or reported", (code, "notices" in report, errors),
              (0, False, ""))
    for name, value in REFUSED.items():
        code, _, errors = doctor(**{name: value})
        ctx.check(f"a bad {name} is refused by name and not repeated",
                  code == 1 and name in errors and CANARY not in errors)
    ctx.witness("tests/unit/test_compact_trigger_configuration.py::"
                "test_compact_trigger_rejects_nonpositive_configuration",
                "a bad CONTEXT_COMPACT_TRIGGER_TOKENS is refused by name and not repeated")
    ctx.equal("a database in the data directory is where the Host keeps it",
              doctor(DATABASE_URL=f"sqlite+aiosqlite:///{owner.data / 'yuki.db'}")[0], 0)
    code, _, errors = doctor(DATABASE_URL=f"sqlite+aiosqlite:///{owner.data / (CANARY + '.db')}")
    ctx.check("another file in the data directory is refused by the variable's name",
              code == 1 and "DATABASE_URL" in errors and CANARY not in errors)
    ctx.equal("a database elsewhere is refused",
              doctor(DATABASE_URL=f"sqlite+aiosqlite:///{ctx.working / 'yuki.db'}")[0], 1)
    ctx.equal("upstream's defaults for what this Host lacks are not worth a notice",
              "notices" in doctor(VISION_TIMEOUT_SECONDS="120", WEB_SEARCH_DEPTH="advanced")[1], False)
    notices = doctor(vision_timeout_seconds="918273", MODEL_PROFILES_FILE=str(ctx.working / CANARY))[1]["notices"]
    ctx.check("what cannot take effect is reported by name only",
              len(notices) == 2 and notices[0].startswith("VISION_TIMEOUT_SECONDS ")
              and notices[1].startswith("MODEL_PROFILES_FILE ") and CANARY not in str(notices)
              and "918273" not in str(notices))

    notices = doctor(MEMORY_EMBEDDING_API_KEY=CANARY)[1]["notices"]
    ctx.check("a key without an address is reported and not repeated",
              len(notices) == 1 and notices[0].startswith("MEMORY_EMBEDDING_API_KEY ") and CANARY not in notices[0])

    original = file.read_text(encoding="utf-8")
    file.write_text(original + "".join(
        f'\n[[plugins]]\nid="{name}"\nnamespace="{namespace}"\nprogram={json.dumps(sys.executable)}\nargs=[]\n'
        "grants=[]\n" for name, namespace in (("added", "someone.added"), ("env", "official.env"))), encoding="utf-8")
    ctx.equal("PLUGIN_SYSTEM_ENABLED turns off what a person added and nothing official",
              doctor(PLUGIN_SYSTEM_ENABLED="false")[1]["notices"], ["PLUGIN_SYSTEM_ENABLED turns plugin added off"])
    off = "and one it says nothing of keeps them off too, and says how they run"
    ctx.equal(off, doctor()[1]["notices"], ["PLUGIN_SYSTEM_ENABLED is not set, so plugin added is off"])
    kept(ctx, owner, doctor)
    file.write_text(original, encoding="utf-8")
    decided_plugins(ctx, owner, clean)

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with owner.running(environment={**clean, "app_port": str(port), "YUKI_CHARACTER_NAME": "Mio"}):
        ctx.equal("APP_PORT replaces the file's port and leaves its address", owner.address, f"127.0.0.1:{port}")
        ctx.equal("a new deployment's character has YUKI_CHARACTER_NAME",
                  fetch(owner.address, "/client/v1/meta")[1]["character"]["display_name"], "Mio")
    with owner.running(environment={**clean, "YUKI_CHARACTER_NAME": "Rin"}):
        ctx.equal("an existing character keeps its name",
                  fetch(owner.address, "/client/v1/meta")[1]["character"]["display_name"], "Mio")
    ctx.equal("no variable is written to the file", file.read_text(encoding="utf-8"), original)
