"""Offline SnowLuma release checks. Run the Rust owner and the pinned script with a Compose recorder."""
import hashlib
import json
import os
import shutil
import stat
import subprocess


def lifecycle(scene):
    ctx = scene.ctx
    work = ctx.working / "snowluma-deployment"
    (work / "deploy").mkdir(parents=True)
    binary = str(scene.o.svc.checked_argv()[0])
    script = work / "deploy/snowluma.sh"
    shutil.copyfile(ctx.root / "deploy/snowluma.sh", script)
    source = script.read_bytes()
    ctx.equal("the installed launcher matches the upstream release lock",
              hashlib.sha1(b"blob %d\0" % len(source) + source).hexdigest(),
              "b88bc58ae16e4f15fbbf8cc4435e94a9e3703af4")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SNOWLUMA_", "ONEBOT_", "COMPOSE_")) and k != "XDG_RUNTIME_DIR"}

    def cli(*args, changes=None, ok=True):
        result = subprocess.run([binary, *args], cwd=work, env={**env, **(changes or {})},
                                capture_output=True, timeout=15)
        ctx.equal("Rust gateway command " + args[0], result.returncode == 0, ok)
        return result.stdout

    profiles = work / ".env"
    profiles.write_text("# fixture\nCOMPOSE_PROFILES=calendar\nOTHER=unchanged\n", encoding="utf-8")
    qq = work / "snowluma-data"
    qq.mkdir()
    sentinel = qq / "state"
    sentinel.write_text("QQ state", encoding="utf-8")
    log = work / "compose.log"
    # The function shadows docker even where the runner has an installed Docker CLI.
    # Dispatch setup to the actual Rust binary with the fixture mount translated.
    recorder = r'''
docker() {
    # Arguments may contain newlines. A NUL terminates one Compose invocation.
    printf '%s\000' "$*" >> "$TRACE"
    case "$*" in
        *"setup snowluma"*)
            while [ "$1" != setup ]; do shift; done
            shift 4
            "$OWNER" setup snowluma --deployment-root "$PWD" "$@"
            ;;
        *"ps --status running"*) echo fake-service ;;
    esac
}
. "$0"
'''

    def invoke(*args, ok=True):
        log.write_text("", encoding="utf-8")
        result = subprocess.run(["sh", "-c", recorder, str(script), *args], cwd=work, timeout=15,
                                env={**env, "TRACE": str(log), "OWNER": binary}, capture_output=True)
        ctx.equal("SnowLuma launcher " + " ".join(args), result.returncode == 0, ok)
        trace = log.read_bytes().decode("utf-8")
        return trace.removesuffix("\0").split("\0") if trace else []

    def lines():
        return dict(line.split("=", 1) for line in profiles.read_text(encoding="utf-8").splitlines() if "=" in line)
    first = invoke("example/qq:1")
    ctx.equal("short image enables the Bot and gateway", first[-1], "compose up -d bot snowluma")
    configured = lines()
    ctx.equal("the new profile keeps unrelated settings", [configured[k] for k in
              ("COMPOSE_PROFILES", "OTHER", "SNOWLUMA_VNC_HOST")], ["calendar,snowluma", "unchanged", "snowluma"])
    ctx.check("both connection credentials are generated", all(len(configured[k]) > 20 for k in
              ("ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD")))
    ctx.equal("explicit enable starts both services", invoke("enable", "example/qq:2")[-1], first[-1])
    ctx.check("rotation of the image keeps both credentials", all(configured[k] == lines()[k] for k in
              ("ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD")))
    prior = profiles.read_bytes()
    invalid = invoke("enable", "bad\nimage", ok=False)
    ctx.equal("invalid image does not start services", len(invalid), 1)
    ctx.check("the rejected image reaches only the setup preflight",
              invalid[0].startswith("compose run ") and
              invalid[0].endswith(" setup snowluma --deployment-root /deploy --image bad\nimage"))
    ctx.check("invalid setup leaves settings untouched", prior == profiles.read_bytes())
    commands = {action: invoke(action) for action in ("start", "stop", "restart", "status", "logs")}
    ctx.equal("start acts only on the gateway", commands["start"], ["compose up -d --no-deps snowluma"])
    ctx.equal("stop acts only on the gateway", commands["stop"], ["compose --profile snowluma stop snowluma"])
    ctx.equal("restart only recreates the gateway", commands["restart"],
              ["compose up -d --no-deps --force-recreate snowluma"])
    ctx.check("status reads the running supervisor", commands["status"][-1].endswith("healthcheck.py --json"))
    ctx.check("log tail defaults to 200 and accepts an override",
              "--tail 200 " in commands["logs"][0] and "--tail 17 " in invoke("logs", "17")[0])
    disable = invoke("disable")
    ctx.equal("disable preserves other profiles and removes only the built-in display",
              [lines()["COMPOSE_PROFILES"], lines()["SNOWLUMA_VNC_HOST"]], ["calendar", ""])
    ctx.check("disable retains QQ data and credentials", sentinel.read_text() == "QQ state" and all(
        lines()[k] == configured[k] for k in ("ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD")))
    ctx.check("disable removes the container without its volumes", "rm -f snowluma" in disable[2]
              and not any(" -v " in action for action in disable))

    default = json.loads(cli("snowluma-runtime"))
    ctx.equal("default data, hook and independent container and host ports",
              [default[k] for k in ("data", "hook_runtime", "webui_container_port", "webui_host_port", "vnc_port")],
              ["/app/data", "/tmp/runtime-1000", 5099, 5099, None])
    override = {"SNOWLUMA_DATA": str(qq), "SNOWLUMA_REAL_QQ_BIN": binary,
                "SNOWLUMA_HOOK_RUNTIME_DIR": str(work / "hooks"), "SNOWLUMA_WEBUI_HOST_PORT": "6111",
                "SNOWLUMA_VNC_HOST": "display.local"}
    runtime = json.loads(cli("snowluma-runtime", changes=override))
    ctx.equal("external display uses 5900 and host mapping does not replace the container port",
              [runtime[k] for k in ("qq", "hook_runtime", "webui_host_port", "webui_container_port", "vnc_port", "config_present")],
              [binary, override["SNOWLUMA_HOOK_RUNTIME_DIR"], 6111, 5099, 5900, False])
    runtime = json.loads(cli("snowluma-runtime", changes={**override, "SNOWLUMA_VNC_PORT": "6010",
                                                         "SNOWLUMA_WEBUI_PORT": "9099"}))
    ctx.equal("container and external display overrides", (runtime["webui_container_port"], runtime["vnc_port"]),
              (9099, 6010))
    cli("snowluma-runtime", changes={**override, "SNOWLUMA_VNC_PORT": "65536"}, ok=False)
    ctx.equal("missing executable stays unavailable on the CI runner",
              json.loads(cli("snowluma-runtime", changes={"SNOWLUMA_REAL_QQ_BIN": str(work / "absent")}))["qq"],
              next((p for p in ("/opt/QQ/qq", "/usr/bin/qq") if os.access(p, os.X_OK)), None))

    output = qq / "config" / "onebot.json"
    def render(fields=None, ok=True):
        cli("render-snowluma-config", "--output", str(output),
            changes={"ONEBOT_ACCESS_TOKEN": configured["ONEBOT_ACCESS_TOKEN"], **(fields or {})}, ok=ok)
        if ok:
            return json.loads(output.read_text(encoding="utf-8"))["networks"]["wsClients"]

    client, = render()
    ctx.equal("default route and reconnect", (client["url"], client["reconnectIntervalMs"]),
              ("ws://bot:8080/onebot/v11/snowluma/ws", 5000))
    initial = [{"name": "a"}, {"name": "yuki"}, {"name": "b"}, {"name": "yuki"}]
    output.write_text(json.dumps({"networks": {"wsClients": initial, "other": 42}, "keep": 4}))
    for raw, expected in (("", 5000), (" ", 5000), ("bad", 5000), ("0", 1000), ("-50", 1000), ("7007", 7007)):
        result = render({"SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS": raw, "SNOWLUMA_REVERSE_WS_URL": "ws://local.test/ws"})
        ctx.equal("only the first managed client is replaced and interval is normalized",
                  ([i["name"] for i in result], result[1]["url"], result[1]["reconnectIntervalMs"]),
                  (["a", "yuki", "b"], "ws://local.test/ws", expected))
    doc = json.loads(output.read_text())
    ctx.equal("foreign settings survive", [doc["networks"]["other"], doc["keep"]], [42, 4])
    if os.name == "posix":
        ctx.equal("client configuration is owner-only", stat.S_IMODE(output.stat().st_mode), 0o600)
        ctx.equal("environment is owner-only", stat.S_IMODE(profiles.stat().st_mode), 0o600)
    for raw in ("{", "[]", '{"networks":[]}', '{"networks":{"wsClients":{}}}'):
        output.write_text(raw)
        render(ok=False)
        ctx.equal("invalid settings are preserved", output.read_text(), raw)
        ctx.equal("no staging file remains", list(output.parent.glob(".*.tmp")), [])
    return {"commands": commands, "config_merge": True, "external_vnc": runtime["vnc_port"],
            "compose": "recorded", "upstream": "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"}
