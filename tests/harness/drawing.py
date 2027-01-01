"""Drawing on the real owner: who may draw, what each vendor is sent, what is paid once, and what is kept.

Every vendor is a local recorder and every key is synthetic; nothing here reaches a real provider."""

import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import threading
import time
import tomllib
import uuid
import zlib
from collections import namedtuple
from contextlib import closing, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

from tests.harness.compact import Owner, call, reply
from tests.harness.tool_call_isolation import answer as native_answer, receipts
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

E2E = "tests/integration/test_draw_e2e.py::"
VENDORS = "tests/integration/test_draw_providers_e2e.py::"
DEFAULTS_E2E = "tests/integration/test_yuki_image_defaults_e2e.py::"
MODEL_E2E = "tests/integration/test_yuki_image_model_e2e.py::"
TASKS = ("chat_agent", "memory_extraction", "memory_self_reflection", "memory_dream",
         "plugin_agent_session", "utility_structured")
RED, GREEN, BLUE = (200, 30, 30), (30, 160, 60), (30, 60, 200)
# Solid green pictures of other formats: an 8x6 GIF, a 16x12 JPEG and a 10x6 WebP.
GIF = base64.b64decode("R0lGODdhCAAGAIEAACi0PAAAAAAAAAAAACwAAAAACAAGAAAIDgABCBxIsKDBgwgTDgwIADs=")
WEBP = base64.b64decode("UklGRjoAAABXRUJQVlA4IC4AAADwAQCdASoKAAYAAUAmJaACdLoB+AAFIQAA/q4X/yC5YXXI1/6yv5lfzK/3dgAA")
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5"
    "PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAAR"
    "CAAMABADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEG"
    "E1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWG"
    "h4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEB"
    "AQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYk"
    "NOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0"
    "tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwCOiiivnz4o/9k=")
DRAWN_USAGE = {"input_tokens": 20, "output_tokens": 100, "total_tokens": 120}
Drawn = namedtuple("Drawn", "result asked shown")


def picture(color, size=(64, 48)):
    """A solid PNG."""
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))
    row = b"\x00" + bytes(color) * size[0]
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", *size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * size[1])) + chunk(b"IEND", b""))


def jpeg_size(data):
    """The size a JPEG's frame header declares; None when the bytes are no JPEG."""
    if not data.startswith(b"\xff\xd8\xff"):
        return None
    at = 2
    while data[at] == 0xFF:
        marker, length = data[at + 1], struct.unpack("!H", data[at + 2:at + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack("!HH", data[at + 5:at + 9])
            return width, height
        at += 2 + length
    return None


def drawn(*pictures, **extra):
    return ({"created": 1, "data": [{"b64_json": base64.b64encode(p).decode()} for p in pictures],
             "usage": DRAWN_USAGE, **extra}, 0)


def failed(status, code, message="", /, **extra):
    return {"error": {"code": code, "message": message, **extra}}, 0, status


def answered(status, body):
    return body, 0, status


def base(http):
    return f"http://127.0.0.1:{http.server.server_port}/v1"


def profile(url, provider="openai", model="vendor-model", **fields):
    return {"provider": provider, "protocol": "chat_completions", "base_url": url,
            "api_key_env": "DRAW_FIXTURE_KEY", "model": model, "timeout_seconds": 20.0, "max_retries": 0,
            "default_temperature": 0.7, "default_max_output_tokens": 2048, "thinking_mode": "disabled",
            "capabilities": ["tools", "image_input"], **fields}


def inline(value):
    """Every inline picture of a request, in order, whatever the protocol calls it."""
    if isinstance(value, dict):
        if isinstance(value.get("inlineData"), dict):
            return [base64.b64decode(value["inlineData"]["data"])]
        value = list(value.values())
    if isinstance(value, list):
        return [found for item in value for found in inline(item)]
    if isinstance(value, str) and value.startswith("data:image/"):
        return [base64.b64decode(value.partition(",")[2])]
    return []


def answer_of(body, identity):
    """What the model was given for one of its own calls."""
    return json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == identity))


def shown(body, identity):
    """The pictures the request attaches under one call's own observation header."""
    title = f"[Host 工具媒体观察：call_id={identity}；"
    return [item for m in body["messages"] if m["role"] == "user" and isinstance(m["content"], list)
            and str(m["content"][0].get("text", "")).startswith(title) for item in inline(m["content"][1:])]


class Files:
    """Serves one picture address; clearing `files` makes it answer 404."""

    def __init__(self, files):
        self.files, self.asked = files, []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                owner.asked.append(self.path)
                data = owner.files.get(self.path)
                self.send_response(200 if data else 404)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()


class Studio:
    """An owner whose Main answers at `chat`, and whose model file says who draws. The first profile chats."""

    def __init__(self, ctx, name, chat, profiles, route=None, origins=(), extra="", schema=20, remote=False):
        self.ctx, self.chat, self.calls = ctx, chat, 0
        self.o = Owner(ctx, name, schema)
        self.data = self.o.svc.data
        self.o.config(chat, binding=False)
        settings = self.data / "yuki.toml"
        text = settings.read_text().replace(
            "root_slots=8\n", "root_slots=60\n" + "allow_remote=true\n" * remote)
        settings.write_text('model_profiles_file="model_profiles.toml"\n' + text
                            + "\n[media]\ndownload_origins=" + json.dumps(list(origins)) + "\n" + extra)
        secret = self.data / "model_profiles.secrets.json"
        secret.write_text(json.dumps({"version": 1, "keys": {"DRAW_FIXTURE_KEY": "draw-key-synthetic"}}))
        secret.chmod(0o600)
        self.workspace = self.data / "media-inputs"
        self.workspace.mkdir(exist_ok=True)
        self.profiles(profiles, route)

    def profiles(self, profiles, route=None, extra=()):
        """`route` is an explicit image_generation chain; None leaves the purpose unset. `extra` ends the file."""
        lines = ["schema_version = 3"]
        for name, fields in profiles.items():
            lines += [f"[profiles.{name}]", *(f"{key} = {json.dumps(value)}" for key, value in fields.items())]
        head = next(iter(profiles))
        lines += ["[routes]", *(f'{task} = "{head}"' for task in TASKS)]
        if route:
            lines.append(f'image_generation = "{route[0]}"')
            if route[1:]:
                lines += ["[fallbacks]", "image_generation = " + json.dumps(route[1:])]
        lines += extra
        (self.data / "model_profiles.toml").write_text("\n".join(lines) + "\n")

    def open(self, text):
        """One live turn, in which a scene draws as often as it needs."""
        self.event = self.o.human(text)
        self.body, self.answer = self.o.wire(self.chat)

    def close(self):
        reply(self.answer, "done")
        self.o.finished(self.event)

    def call(self, tool, args, identity=None, timeout=12):
        self.calls += 1
        identity = identity or f"{tool}-{self.calls}"
        reply(self.answer, calls=[call(identity, tool, args)])
        self.body, self.answer = self.o.wire(self.chat, timeout)
        return answer_of(self.body, identity)

    def draw(self, args, *steps):
        """Draws once. Each step is the vendor that must be asked next and its answer, or a function that
        gives the answer once the request is there."""
        self.calls += 1
        identity = f"draw-{self.calls}"
        reply(self.answer, calls=[call(identity, "draw", args)])
        asked = []
        for vendor, answer in steps:
            path, raw, q = vendor.wires.get(timeout=12)
            asked.append((path, raw))
            q.put(answer() if callable(answer) else answer)
        self.body, self.answer = self.o.wire(self.chat)
        return Drawn(answer_of(self.body, identity), asked, shown(self.body, identity))

    def attempts(self, result):
        """Each physical request of one run, with its usage as recorded."""
        rows = self.o.rows("SELECT profile_id,model,state,refusal,not_accepted,usage_json FROM model_attempts "
                           "WHERE logical=? ORDER BY ordinal", "drawing:" + result["id"])
        return [dict(zip(("profile", "model", "state", "refusal", "not_accepted", "usage"),
                         (*row[:5], json.loads(row[5]) if row[5] else None))) for row in rows]

    def requests(self):
        return self.o.rows("SELECT count(*) FROM model_attempts WHERE logical LIKE 'drawing:%'")[0][0]

    def file(self, path):
        return self.workspace / path.removeprefix("/workspace/")

    def execution(self):
        return self.o.rows("SELECT id FROM executions WHERE source=?", self.event)[0][0]


# case: (first vendor's answer, error, whether the route's second vendor draws instead)
ENDINGS = {
    "content": (failed(400, "moderation_blocked"), "content_refused", False),
    "quota": (failed(429, "insufficient_quota"), "quota_exhausted", True),
    "rate": (failed(429, "rate_limit_exceeded"), "rate_limited", True),
    "model": (failed(404, "model_not_found"), "model_unavailable", True),
    "verification": (failed(403, "", "Your organization must be verified to use the model"), "key_rejected", True),
    "overloaded": (failed(503, "server_is_overloaded"), "provider_overloaded", True),
    "key": (failed(401, "invalid_api_key"), "key_rejected", True),
    "request": (failed(400, "invalid_value", "size is not supported"), "request_refused", False),
    "support": (failed(500, "server_error", "Contact support with your API key identifier (1008)"),
                "provider_failed", False),
    "foreign_quota": (failed(500, "1008"), "provider_failed", False),
    "foreign_model": (failed(400, "1211"), "request_refused", False),
    "server": (failed(500, "server_error"), "provider_failed", False),
    "gateway_timeout": (failed(504, ""), "draw_outcome_unknown", False),
    "gateway_conflict": (failed(504, "insufficient_quota"), "draw_outcome_unknown", False),
    "disconnected": (None, "draw_outcome_unknown", False),
    "empty": (({"data": []}, 0), "no_image", False),
    "corrupt": (drawn(b"not a picture"), "invalid_image", False),
    "cut_off": (drawn(picture(BLUE, (400, 300))[:-200]), "invalid_image", False),
}
# A refusal that reports any count or cost was worked on, so the spare may not be asked.
WORKED = {
    "cost": (429, {"error": {"code": "rate_limit_exceeded"}, "usage": {"cost": 0.012345}}, "rate_limited"),
    "tokens": (503, {"usage": {"input_tokens": 12}}, "provider_overloaded"),
    "detail": (503, {"usage": {"input_tokens_details": {"image_tokens": 3}}}, "provider_overloaded"),
}


# An error that shows a picture, says it succeeded or cannot be read proves nothing about the picture.
UNPROVEN = {
    "a picture": (503, {"error": {"code": "server_is_overloaded"},
                        "data": [{"b64_json": base64.b64encode(b"late").decode()}]}),
    "an address": (429, {"error": {"code": "rate_limit_exceeded"}, "images": [{"url": "http://127.0.0.1:1/a.png"}]}),
    "a success": (529, {"status": "succeeded"}),
    "no JSON": (503, b"<html>busy</html>"),
    "a picture inside it": (429, {"error": {"code": "insufficient_quota", "data": [{"b64_json": "YQ=="}]}}),
    "a success beside it": (200, {"status": "succeeded", "error": {"code": "insufficient_quota"}}),
    "status 200 and no JSON": (200, b"<html>ok</html>"),
}
# T4537: a failed answer that was worked on, its named error, and its (input tokens, reported cost).
SPENT = {
    "rate": (429, {"error": {"code": "rate_limit_exceeded"}}, "rate_limited", (None, 12345)),
    "tokens": (503, {"usage": {"input_tokens": 12}}, "provider_overloaded", (12, None)),
    "gemini": (429, {"usageMetadata": {"promptTokenCount": 12}}, "rate_limited", (12, None)),
    "thinking": (429, {"usageMetadata": {"thoughtsTokenCount": 7}}, "rate_limited", (None, None)),
    "detail": (503, {"usage": {"input_tokens_details": {"image_tokens": 3}}}, "provider_overloaded", (None, None)),
    "embedded": (200, {"data": [{"error": {"code": "1008"}}]}, "quota_exhausted", (None, 12345)),
    "empty": (200, {"data": []}, "no_image", (None, 12345)),
    "timeout": (504, {}, "draw_outcome_unknown", (None, 12345)),
}


def spent(ctx, evidence):
    """A failed drawing keeps what its vendor said it used, and buys no second picture."""
    seen = {}
    with Recorder() as chat, Recorder("/") as vendor, Recorder("/v1/images/generations") as spare:
        origin = f"http://127.0.0.1:{vendor.server.server_port}"
        studio = Studio(ctx, "draw-spent", chat, {"main": profile(base(chat))})
        for case, (status, body, error, (tokens, cost)) in SPENT.items():
            body, gemini = dict(body), "usageMetadata" in body
            if "usage" not in body and not gemini:
                body["usage"] = {"cost": 0.012345}
            art = (profile(origin + "/v1beta", "gemini", "spent-" + case, protocol="gemini") if gemini else
                   profile(origin + "/v1", "minimax" if case == "embedded" else "openai", "spent-" + case))
            studio.profiles({"main": profile(base(chat)), "art": art, "spare": profile(base(spare))}, ["art", "spare"])
            with studio.o.svc.running():
                studio.open("只画一次 " + case)
                got = studio.draw({"prompt": "只画一次"}, (vendor, answered(status, body))).result
                again = studio.call("read_command", {"id": got["id"]})
                rows, line = studio.attempts(got), usage_line(studio, model="spent-" + case)
                seen[case] = {"error": got.get("error"), "attempts": rows, "line": line}
                once = f"a failed drawing ({case}) is asked once, never of the spare, and read again as it ended"
                ctx.equal(once, (len(rows), vendor.wires.empty(), spare.wires.empty(), got.get("error"),
                                 again.get("error")), (1, True, True, error, error))
                kept = f"a failed drawing ({case}) keeps exactly what its vendor reported"
                ctx.equal(kept, (rows[0]["usage"]["total"], rows[0]["usage"]["input"], rows[0]["usage"]["billed_microusd"]),
                          (None, tokens, cost))
                summed = f"the usage line counts the failed drawing ({case}) as failed, with its cost or as unpriced"
                ctx.equal(summed, ("请求 1 次，失败 1 次" in line, "1 次用量不全" in line, "画图费用 0.012345" in line,
                                   "1 次未报费用" in line), (True, True, cost is not None, cost is None))
                ctx.witness(f"{E2E}test_failed_drawing_keeps_its_usage_without_buying_a_second_picture[{case}-{status}-"
                            f"response{list(SPENT).index(case)}-{error}]", once, kept, summed)
                studio.close()
    evidence["spent"] = seen


class Refusing:
    """An HTTPS proxy that writes down which host each connection asks for and opens none."""

    def __enter__(self):
        self.asked, owner = [], self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_CONNECT(self):
                owner.asked.append(self.path)
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()


def addresses(ctx, evidence):
    """The public address each configuration draws at. The proxy opens no connection, so no vendor is reached."""
    workspace = "fixture.cn-beijing.maas.aliyuncs.com"
    compatible = f"https://{workspace}/compatible-mode/v1"
    ark = "https://ark.cn-beijing.volces.com/api/v3"
    openai = "https://api.openai.com/v1"
    seen = {}
    with Recorder() as chat, Refusing() as proxy:
        studio = Studio(ctx, "draw-addresses", chat, {"main": profile(base(chat), "deepseek")}, remote=True)
        environment = {**os.environ, "HTTPS_PROXY": f"http://127.0.0.1:{proxy.server.server_port}", "NO_PROXY": ""}
        environment.pop("https_proxy", None)
        environment.pop("no_proxy", None)
        studio.file("/workspace/a.png").write_bytes(picture(RED))
        edit = {"prompt": "雪", "references": [{"what": "原图", "path": "/workspace/a.png"}]}

        def draws(title, *requests):
            """Each request's error, the host its connection asked for, and the address it was written for."""
            found = []
            with studio.o.svc.running(environment=environment):
                studio.open(title)
                for args in requests:
                    before = len(proxy.asked)
                    got = studio.draw(args).result
                    row = studio.o.rows("SELECT request_json FROM model_requests WHERE id=?",
                                        "drawing:" + got["id"]) if "id" in got else []
                    found.append((got.get("error"), proxy.asked[before:],
                                  json.loads(row[0][0])["url"] if row else None))
                studio.close()
            seen[title] = found
            return found

        for label, address, provider, path in (("ark", ark, "doubao", "generations"),
                                               ("workspace", compatible, "qwen", "generations")):
            studio.profiles({"main": profile(base(chat), "openai_compatible"),
                             "art": profile(address, provider, capabilities=[])}, ["art"])
            host = address.split("/")[2] + ":443"
            kept = f"a configured {label} address is kept for drawing and editing"
            ctx.equal(kept, draws(label, {"prompt": "雨"}, edit),
                      [("provider_unreachable", [host], address + "/images/generations"),
                       ("provider_unreachable", [host], address + "/images/" + path)])
            ctx.witness(f"{E2E}test_configured_roots_for_generation_and_edit[{label}-{address}-{provider}-"
                        "chat_completions-generations]", kept,
                        f"{provider} is sent its documented drawing request and shows its picture",
                        f"{provider} is sent its documented editing request, or refused before any")

        # The workspace's own key draws without a route, at the workspace's own host. Its Main is answered here.
        studio.profiles({"main": profile(base(chat), "deepseek"), "own": profile(compatible, "openai_compatible")})
        own = "a Qwen workspace address draws at its own host"
        ctx.equal(own, draws("own workspace", {"prompt": "天空"}),
                  [("provider_unreachable", [workspace + ":443"], compatible + "/images/generations")])
        ctx.witness(E2E + "test_workspace_endpoint_keeps_the_configured_host", own,
                    "qwen is sent its documented drawing request and shows its picture")

        for role in ("vision", "embedding", "asr"):
            outcomes = []
            for enabled, address in ((True, openai + "/different"), (False, openai), (True, openai)):
                fields = {"enabled": enabled, "base_url": address, "model": "auxiliary", "api_key_env": "DRAW_FIXTURE_KEY"}
                if role == "embedding":
                    fields["provider"] = "openai_compatible"
                studio.profiles({"main": profile(base(chat), "deepseek")}, extra=[
                    f"[{role}]", *(f"{key} = {json.dumps(value)}" for key, value in fields.items())])
                outcomes += draws(f"{role} {enabled} {address}", {"prompt": "海"})
            only = f"a {role} key draws only while it is enabled and only at its own vendor's address"
            ctx.equal(only, outcomes, [("no_image_model", [], None)] * 2 + [
                ("provider_unreachable", ["api.openai.com:443"], openai + "/images/generations")])
            ctx.witness(f"{E2E}test_auxiliary_key_only_draws_at_its_own_provider[{role}]", only,
                        "openai is sent its documented drawing request and shows its picture")
    evidence["addresses"] = seen


def usage_line(studio, **chosen):
    """What `/ai admin usage` says of the calls these filters choose."""
    return studio.o.op("control", "read", "model.stats", json.dumps(
        {"range": "all", "timezone": "UTC", "text": True, **chosen}))["line"]


def failures(ctx, evidence):
    """Each failure is named, paid at most once, and only a certain non-drawing under the operator's own
    route reaches the second vendor."""
    green = picture(GREEN)
    with Recorder() as first, Recorder("/v1/images/generations") as second:
        studio = Studio(ctx, "draw-failures", first, {
            "main": profile(base(first)), "art": profile(base(first), model="first-model"),
            "spare": profile(base(second), model="second-model")}, ["art", "spare"])
        seen = {}
        with studio.o.svc.running():
            studio.open("画图失败的各种情况")
            for case, (answer, error, falls_back) in ENDINGS.items():
                steps = [(first, answer)] + ([(second, drawn(green))] if falls_back else [])
                got = studio.draw({"prompt": "一只猫"}, *steps)
                rows = studio.attempts(got.result)
                seen[case] = {"result": {k: v for k, v in got.result.items() if k not in ("id", "images")},
                              "attempts": rows}
                asked = f"drawing failure {case}: the spare is asked only when nothing can have been drawn"
                ctx.equal(asked, (len(got.asked), first.wires.empty(), second.wires.empty()),
                          (1 + falls_back, True, True))
                told = f"drawing failure {case}: Yuki gets the spare's picture, or the named failure and no picture"
                ctx.equal(told, (got.result.get("status"), got.shown) if falls_back
                          else (got.result.get("ok"), got.result.get("error"), bool(got.result.get("message")),
                                got.shown),
                          ("succeeded", [green]) if falls_back else (False, error, True, []))
                counted = f"drawing failure {case}: each request is recorded under the model that was asked"
                ctx.equal(counted, [row["model"] for row in rows], ["first-model"] + ["second-model"] * falls_back)
                ctx.witness(f"{E2E}test_each_failure_is_explained_and_paid_at_most_once[{case}]", asked, told, counted)
                if error == "draw_outcome_unknown":
                    ctx.equal(f"drawing failure {case}: the request stays unknown", rows[0]["state"], "unknown")
            for case, (status, body, error) in WORKED.items():
                got = studio.draw({"prompt": "只画一次"}, (first, answered(status, body)))
                rows = studio.attempts(got.result)
                seen["worked-" + case] = {"error": got.result.get("error"), "attempts": rows}
                ctx.equal(f"a drawing refusal that reports {case} never buys a second picture",
                          (got.result.get("error"), len(rows), rows[0]["not_accepted"], second.wires.empty()),
                          (error, 1, 0, True))
            for case, (status, body) in UNPROVEN.items():
                got = studio.draw({"prompt": "只画一次"}, (first, answered(status, body)))
                rows = studio.attempts(got.result)
                seen["unproven-" + case] = {"error": got.result.get("error"), "attempts": rows}
                ctx.equal(f"a drawing error with {case} is unknown and never buys a second picture",
                          (got.result.get("error"), [row["state"] for row in rows], second.wires.empty()),
                          ("draw_outcome_unknown", ["unknown"], True))
            ctx.equal("a refused drawing keeps the cost its vendor reported",
                      seen["worked-cost"]["attempts"][0]["usage"]["billed_microusd"], 12345)

            zero = {"error": {"code": "rate_limit_exceeded"}, "usage": {"total_tokens": 0}}
            def moved():
                return int(re.search(r"转到备用 (\d+) 次", usage_line(studio))[1])

            earlier = moved()
            switched = studio.draw({"prompt": "画一张"}, (first, answered(429, zero)), (second, drawn(green)))
            fact = studio.o.op("profiles", "fallbacks").get("model_fallback:image_generation")
            ctx.equal("a drawing the spare answered is reported as a switch", fact,
                      {"chain": ["art", "spare"], "healthy": False, "state": "spare", "durable": True})
            blue = picture(BLUE)
            got = studio.draw({"prompt": "画一张"}, (first, drawn(blue)))
            fact = studio.o.op("profiles", "fallbacks").get("model_fallback:image_generation")
            ctx.equal("the next drawing asks the head again and clears the switch",
                      (got.shown, fact.get("state"), fact.get("healthy")), ([blue], "art", True))
            summed = "a fallback is one switch in the usage line, and the refusal's zero usage is kept"
            ctx.equal(summed, (moved() - earlier, studio.attempts(switched.result)[0]["usage"]["total"], switched.shown,
                               [len(item.asked) for item in (switched, got)], second.wires.empty()),
                      (1, 0, [green], [2, 1], True))
            ctx.witness(E2E + "test_image_fallback_is_one_switch_and_the_next_call_uses_the_head",
                        "a drawing the spare answered is reported as a switch",
                        "the next drawing asks the head again and clears the switch", summed)
            studio.close()
    evidence["failures"] = seen


def references(ctx, evidence):
    """What can fail for free fails before anything is paid; what is drawn is kept under its real format."""
    blue, green = picture(BLUE), picture(GREEN)
    with Recorder() as http, Files({"/files/a.png": JPEG}) as files:
        address = files.origin + "/files/a.png"
        studio = Studio(ctx, "draw-references", http, {"main": profile(base(http))}, origins=[files.origin])
        ok = {"what": "原图", "path": "/workspace/ok.png"}
        bad = {"missing_file": {"path": "/workspace/none.png"}, "text_file": {"path": "/workspace/notes.png"},
               "unknown_event": {"event_id": 999999, "attachment": 0},
               "unknown_artifact": {"artifact_id": "00000000-0000-0000-0000-000000000000"},
               "two_sources": {"path": "/workspace/ok.png", "event_id": 1, "attachment": 0}}
        studio.file("/workspace/ok.png").write_bytes(picture(RED))
        studio.file("/workspace/notes.png").write_text("only words", encoding="utf-8")
        seen = {}
        with studio.o.svc.running():
            studio.open("参考图")
            for case, reference in bad.items():
                seen[case] = studio.draw({"prompt": "改一下", "references": [ok, {"what": "另一张", **reference}]}).result
            seen["too_many"] = studio.draw({"prompt": "改一下", "references": [ok] * 17}).result
            named = "each unusable reference is named by its place"
            ctx.equal(named, {case: (seen[case].get("ok"), "第2张参考图" in seen[case]["message"]) for case in bad},
                      dict.fromkeys(bad, (False, True)))
            many = "more references than any vendor takes are refused as too many"
            ctx.equal(many, seen["too_many"].get("error"), "too_many_references")
            free = "no unusable reference reaches a vendor or is counted"
            ctx.equal(free, (http.wires.empty(), studio.requests()), (True, 0))
            ctx.witness(E2E + "test_a_bad_reference_is_named_before_anything_is_paid", named, many, free)

            # A plain file where the pictures' directory belongs: nothing could be kept.
            blocked = studio.workspace / "drawings"
            blocked.write_text("in the way")
            refused = studio.draw({"prompt": "一只猫"}).result
            blocked.unlink()
            ctx.equal("a drawing that could not be kept is never requested",
                      (refused.get("error"), studio.requests()), ("workspace_unavailable", 0))

            got = studio.draw({"prompt": "一只猫"}, (http, drawn(blue)))
            image = got.result["images"][0]
            ctx.equal("a drawing answers with its path, format and size", {**image, "path": None},
                      {"path": None, "format": "png", "width": 64, "height": 48})
            ctx.equal("the picture is kept byte for byte where the result says",
                      (image["path"], studio.file(image["path"]).read_bytes() == blue),
                      (f"/workspace/drawings/{got.result['id'][:8]}-1.png", True))
            viewed = studio.call("view_file", {"path": image["path"]}, "view-drawn")
            ctx.equal("the path a drawing gives is one view_file reads",
                      (viewed.get("sha256"), shown(studio.body, "view-drawn")),
                      (hashlib.sha256(blue).hexdigest(), [blue]))
            # Another run's picture already has the short name this one would get.
            taken = []

            def occupied():
                ((run,),) = studio.o.rows("SELECT id FROM drawings WHERE state='running'")
                taken.append(studio.workspace / "drawings" / f"{run[:8]}-1.png")
                taken[0].write_bytes(b"an earlier picture")
                return drawn(green)

            got_beside = studio.draw({"prompt": "一只猫"}, (http, occupied)).result
            ctx.equal("a drawing whose short name is taken is kept under its whole id beside the other",
                      (got_beside["images"][0]["path"], studio.file(got_beside["images"][0]["path"]).read_bytes() == green,
                       taken[0].read_bytes()),
                      (f"/workspace/drawings/{got_beside['id']}-1.png", True, b"an earlier picture"))
            # A drawn file is itself a reference for the next drawing.
            edit = studio.draw({"prompt": "加一只鸟", "references": [{"what": "刚画的图", "path": image["path"]}]},
                               (http, drawn(green)))
            path, raw = edit.asked[0]
            ctx.equal("a drawn picture is edited by its own path",
                      (path, [jpeg_size(item) for item in inline(json.loads(raw))]), ("/v1/images/edits", [(64, 48)]))
            stored = studio.o.rows("SELECT request_json FROM model_requests WHERE id=?",
                                   "drawing:" + edit.result["id"])[0][0]
            ctx.check("the stored request names its picture by digest and keeps no bytes or key",
                      "sha256:" in stored and base64.b64encode(inline(json.loads(raw))[0]).decode() not in stored
                      and "draw-key-synthetic" not in stored)
            studio.close()

        studio.profiles({"main": profile(base(http), "zhipu")})
        with studio.o.svc.running():
            studio.open("供应商只给地址")
            got = studio.draw({"prompt": "一片草地", "format": "png"}, (http, ({"data": [{"url": address}]}, 0)))
            image = got.result["images"][0]
            by_bytes = "a picture given as an address is fetched at once and named by its bytes"
            ctx.equal(by_bytes, (image["format"], image["path"].endswith(".jpg"), got.shown,
                                 studio.file(image["path"]).read_bytes() == JPEG), ("jpeg", True, [JPEG], True))
            files.files.clear()
            gone = studio.draw({"prompt": "一片草地"}, (http, ({"data": [{"url": address}]}, 0)))
            kept = "a paid picture that cannot be fetched is reported with its address and not drawn again"
            ctx.equal(kept, (gone.result.get("error"), address in gone.result["message"], http.wires.empty(),
                             [row["state"] for row in studio.attempts(gone.result)]),
                      ("image_download_failed", True, True, ["response"]))
            ctx.witness(E2E + "test_a_result_by_address_is_fetched_at_once_and_named_by_its_bytes", by_bytes, kept)
            signed = address + "?Expires=1&Signature=what%2Fopens%2Bit"
            given = studio.draw({"prompt": "一片草地"}, (http, ({"data": [{"url": signed}]}, 0)))
            ctx.equal("a signed address of a paid picture is given whole, so that it can still be saved",
                      (given.result.get("error"), signed in given.result["message"]), ("image_download_failed", True))
            told = {}
            for case, repeats in (("its key", address + "?key=draw-key-synthetic"),
                                  ("its key encoded", address + "?key=draw%2Dkey%2dsynthetic"),
                                  ("a user", address.replace("://", "://somebody:word@"))):
                got = studio.draw({"prompt": "一片草地"}, (http, ({"data": [{"url": repeats}]}, 0)))
                told[case] = got.result.get("error"), "/files/a.png" in got.result["message"]
            ctx.equal("an address that repeats the deployment's key, or names a user, is not given",
                      told, dict.fromkeys(told, ("image_download_failed", False)))
            ctx.equal("an address that carries the deployment's key is not asked for the picture either",
                      [path for path in files.asked if "key=" in path], [])
            ctx.equal("no stored result holds the deployment's key",
                      studio.o.rows("SELECT (SELECT count(*) FROM drawings WHERE instr(lower(result),'draw-key')"
                                    " OR instr(lower(result),'draw%2d'))+(SELECT count(*) FROM model_attempts"
                                    " WHERE instr(lower(response),'draw-key') OR instr(lower(response),'draw%2d'))"
                                    "+(SELECT count(*) FROM operations WHERE instr(lower(result),'draw-key')"
                                    " OR instr(lower(result),'draw%2d'))"), [(0,)])
            studio.close()

        studio.profiles({"main": profile(base(http), "minimax")})
        with studio.o.svc.running():
            studio.open("三联画")
            body, _ = drawn(blue, b"broken", green)
            body["data"].append({"error": {"code": "1027", "message": "output blocked"}})
            got = studio.draw({"prompt": "三联画"}, (http, (body, 0)))
            partly = "one lost picture keeps the others and says how many are missing"
            ctx.equal(partly, (got.shown, len(got.result["images"]), got.result["message"].startswith("另有 2 张")),
                      ([blue, green], 2, True))
            ctx.witness(E2E + "test_one_failed_picture_keeps_the_others", partly)
            studio.close()

        # The vendor's own cost is kept; a drawing it did not price is unpriced, never free.
        studio.profiles({"main": profile(base(http), "openrouter")})
        with studio.o.svc.running():
            studio.open("两张图的费用")
            priced = studio.draw({"prompt": "海"}, (http, drawn(blue, usage={"cost": 0.012345}))).result
            unpriced = studio.draw({"prompt": "海"}, (http, drawn(blue))).result
            root = studio.o.rows("SELECT root FROM budget_members WHERE execution=?", studio.execution())[0][0]
            usage = studio.o.svc.command("operator", "model", "usage", root,
                                         name="command operator model usage <drawing root> succeeds")
            prices = {r["logical"]: (r.get("price"), (r["usage"] or {}).get("billed_microusd"))
                      for r in usage["physical_receipts"] if "price" in r}
            ctx.equal("a drawing is priced only by its vendor's own receipt", prices,
                      {"drawing:" + priced["id"]: ("reported", 12345), "drawing:" + unpriced["id"]: ("unpriced", None)})
            line = usage_line(studio, provider="openrouter")
            summed = "the usage line sums what the vendor charged and counts what it did not price"
            ctx.check(summed, "openrouter 画图费用 0.012345（供应商计费单位）" in line and "画图 1 次未报费用" in line)
            # Read again, the first drawing is neither bought nor counted a second time.
            again = studio.call("read_command", {"id": priced["id"]})
            repeated = "a drawing read again is charged once"
            ctx.equal(repeated, (again.get("status"), usage_line(studio, provider="openrouter"), http.wires.empty()),
                      ("succeeded", line, True))
            ctx.witness(E2E + "test_drawing_billing_is_only_the_amount_reported", summed, repeated,
                        "a drawing is priced only by its vendor's own receipt")
            studio.close()
        # Yuki's own environment does not answer: there is nowhere to keep a picture.
        studio.profiles({"main": profile(base(http))})
        with studio.o.svc.running(environment={**os.environ, "YUKI_ENV_MANAGER_SOCKET": str(ctx.working / "absent.sock")}):
            before = studio.requests()
            studio.open("环境断开")
            down = studio.draw({"prompt": "一只猫"}).result
            unreachable = "a drawing is not paid for while Yuki's environment is unreachable"
            ctx.equal(unreachable, (down.get("error"), http.wires.empty(), studio.requests() - before),
                      ("sandbox_unavailable", True, 0))
            ctx.witness(E2E + "test_nothing_is_paid_while_her_environment_is_unreachable", unreachable)
            studio.close()
        evidence["references"] = {"refusals": seen, "address_gone": gone.result["error"]}


def routes(ctx, evidence):
    """Which key draws when no route is set, and an explicit route at once after it is saved."""
    blue, green = picture(BLUE), picture(GREEN)
    seen = {}
    with Recorder() as http, Recorder("/v1/images/generations") as other:
        relay = profile(base(http), "openai_compatible")
        studio = Studio(ctx, "draw-routes", http, {"main": relay})
        with studio.o.svc.running():
            studio.open("没有能画图的 key")
            result = studio.draw({"prompt": "一只猫"}).result
            ctx.equal("a deployment whose keys cannot draw says what is missing and asks nobody",
                      (result.get("error"), "OpenAI" in result["message"], http.wires.empty(), studio.requests()),
                      ("no_image_model", True, True, 0))
            # The operator saves a route; the next call uses it without a restart.
            view = studio.o.op("profiles", "read")
            document = view["document"]
            document["profiles"]["pictures"] = {**document["profiles"]["main"], "base_url": base(other),
                                                "model": "picture-model"}
            document["routes"]["image_generation"] = "pictures"
            saved = studio.o.svc.command("operator", "profiles", "apply", json.dumps(
                {"request_id": str(uuid.uuid4()), "expected_revision": view["revision"], "document": document}),
                name="command operator profiles apply <image route> succeeds")
            ctx.equal("an image route is applied without a restart", saved["effective_state"]["status"], "applied")
            got = studio.draw({"prompt": "海"}, (other, drawn(blue)))
            ctx.equal("a saved image route draws at once with the model it names",
                      (json.loads(got.asked[0][1])["model"], got.shown), ("picture-model", [blue]))
            read = studio.o.op("profiles", "read")
            ctx.equal("drawing is a purpose that needs no route",
                      ("image_generation" in read["tasks"], read["optional_tasks"], read["valid"]),
                      (False, ["image_generation"], True))
            document = read["document"]
            del document["routes"]["image_generation"]
            del document["profiles"]["pictures"]
            studio.o.svc.command("operator", "profiles", "apply", json.dumps(
                {"request_id": str(uuid.uuid4()), "expected_revision": read["revision"], "document": document}),
                name="command operator profiles apply <no image route> succeeds")
            after = studio.draw({"prompt": "海"}).result
            ctx.equal("a removed image route stops drawing at once", (after.get("error"), other.wires.empty()),
                      ("no_image_model", True))
            ctx.witness(E2E + "test_a_route_saved_with_the_model_configuration_is_used_at_once",
                        "a deployment whose keys cannot draw says what is missing and asks nobody",
                        "a saved image route draws at once with the model it names",
                        "drawing is a purpose that needs no route", "a removed image route stops drawing at once")
            studio.close()

        for case, provider in (("deepseek_only", "deepseek"), ("unknown_relay", "openai_compatible")):
            studio.profiles({"main": profile(base(http), provider)})
            with studio.o.svc.running():
                before = studio.requests()
                studio.open("画不了的 key " + case)
                result = studio.draw({"prompt": "一只猫"}).result
                missing = f"with only a {provider} chat key Yuki is told what is missing"
                ctx.equal(missing, (result.get("ok"), result.get("error"), "OpenAI" in result["message"],
                                    "key" in result["message"], studio.requests() - before),
                          (False, "no_image_model", True, True, 0))
                ctx.witness(f"{E2E}test_without_a_key_that_draws_she_is_told_what_is_missing[{case}]", missing)
                studio.close()

        # A plan login may chat and never draws, whatever vendor its address names.
        for case, chats in (("chatgpt_plan", {**profile(base(http)), "oauth_account": "main"}),
                            ("anthropic", profile(None, "anthropic", protocol="anthropic_messages"))):
            native = case == "anthropic"
            with Recorder("/v1/messages") if native else nullcontext(http) as wire:
                studio.profiles({"main": {**chats, "base_url": base(wire)}})
                with studio.o.svc.running():
                    before = studio.requests()
                    studio.event = studio.o.human("画不了的 key " + case)
                    body, q = studio.o.wire(wire)
                    if native:
                        q.put((native_answer("anthropic_messages", [("draw-native", "draw", '{"prompt": "一只猫"}')]), 0))
                        body, q = studio.o.wire(wire)
                        result = dict(receipts("anthropic_messages", body))["draw-native"]
                        q.put((native_answer("anthropic_messages"), 0))
                    else:
                        reply(q, calls=[call("draw-plan", "draw", {"prompt": "一只猫"})])
                        body, q = studio.o.wire(wire)
                        result = answer_of(body, "draw-plan")
                        reply(q, "done")
                    studio.o.finished(studio.event)
                    missing = f"with only a chat model that cannot draw ({case}) Yuki is told what is missing"
                    ctx.equal(missing, (result.get("ok"), result.get("error"), "OpenAI" in result["message"],
                                        "key" in result["message"], studio.requests() - before),
                              (False, "no_image_model", True, True, 0))
                    ctx.witness(f"{E2E}test_without_a_key_that_draws_she_is_told_what_is_missing[{case}]", missing)

        plan = {**profile(base(other)), "oauth_account": "main"}
        studio.profiles({"main": profile(base(http)), "art": plan}, ["art"])
        with studio.o.svc.running():
            studio.open("套餐登录")
            result = studio.draw({"prompt": "一只猫"}).result
            ctx.equal("a route to a plan login is refused by name and no other key draws",
                      (result.get("error"), "image_generation" in result["message"], other.wires.empty()),
                      ("no_image_model", True, True))
            ctx.witness(E2E + "test_a_route_to_the_chatgpt_plan_says_so",
                        "a route to a plan login is refused by name and no other key draws")
            studio.close()

        studio.profiles({"main": profile(base(http)), "other": profile(base(other), "xai")})
        with studio.o.svc.running():
            studio.open("没有设路由")
            got = studio.draw({"prompt": "一只猫"}, (http, failed(429, "slow_down")))
            alone = "without a route a refused key never moves on to another provider"
            ctx.equal(alone, (got.result.get("error"), len(got.asked), other.wires.empty()), ("rate_limited", 1, True))
            ctx.witness(E2E + "test_the_chat_key_alone_never_moves_on_to_another_provider", alone)
            studio.close()

        studio.profiles({"main": profile(base(http), "deepseek"), "a": profile(base(http), "xai"),
                         "b": profile(base(http), "openai")})
        with studio.o.svc.running():
            studio.open("聊天的 key 画不了")
            got = studio.draw({"prompt": "一只猫"}, (http, drawn(green)))
            first = "the first key that draws is used when the chat key cannot"
            ctx.equal(first, (json.loads(got.asked[0][1])["model"], got.shown), ("grok-imagine-image-2.0", [green]))
            ctx.witness(E2E + "test_the_first_key_that_draws_is_used_when_the_chat_key_cannot", first)
            studio.close()

        studio.profiles({"main": profile(base(http), "openai", api_key_env=""), "other": profile(base(http), "xai")})
        with studio.o.svc.running():
            studio.open("没有 key 的连接")
            got = studio.draw({"prompt": "天空"}, (http, drawn(blue)))
            keyless = "a connection without a key does not take a drawing from one that has it"
            ctx.equal(keyless, (json.loads(got.asked[0][1])["model"].startswith("grok-"), got.shown), (True, [blue]))
            ctx.witness(E2E + "test_empty_api_key_does_not_preempt_other_vendors", keyless)
            studio.close()

        # The operator's own address is used as written, for drawing and for editing.
        studio.file("/workspace/a.png").write_bytes(picture(RED))
        root = f"http://127.0.0.1:{other.server.server_port}/team-a/private/v2"
        for label, provider, protocol in (("custom", "openai", "anthropic_messages"),
                                          ("gateway", "openai_compatible", "chat_completions")):
            studio.profiles({"main": relay, "art": profile(root, provider, protocol=protocol, capabilities=[])}, ["art"])
            with studio.o.svc.running():
                studio.open("自己的地址 " + label)
                made = studio.draw({"prompt": "雨"}, (other, drawn(blue)))
                edited = studio.draw({"prompt": "雪", "references": [{"what": "原图", "path": "/workspace/a.png"}]},
                                     (other, drawn(blue)))
                kept = f"a configured {label} address is kept for drawing and editing"
                ctx.equal(kept, (made.asked[0][0], edited.asked[0][0], made.shown, edited.shown),
                          ("/team-a/private/v2/images/generations", "/team-a/private/v2/images/edits", [blue], [blue]))
                ctx.witness(f"{E2E}test_configured_roots_for_generation_and_edit[{label}-/team-a/private/v2-"
                            f"{provider}-{protocol}-edits]", kept)
                studio.close()
        seen["custom_address"] = made.asked[0][0]

        # A profile's own drawing defaults: an edit model for editing alone, and the call's choice before them.
        defaults = {"image_edit_model": "retouch", "image_aspect": "portrait", "image_format": "jpeg"}
        silicon = profile(base(http), "siliconflow", **defaults)
        edit = {"prompt": "换成蓝色", "references": [{"path": "/workspace/a.png", "what": "海"}]}
        bodies = []
        studio.profiles({"main": silicon})
        with studio.o.svc.running():
            studio.open("画图默认值")
            for args in ({"prompt": "海"}, edit):
                bodies.append(json.loads(studio.draw(args, (http, drawn(blue))).asked[0][1]))
            studio.close()
        silicon.pop("image_edit_model")
        studio.profiles({"main": silicon})
        with studio.o.svc.running():
            studio.open("供应商自己的改图模型")
            bodies.append(json.loads(studio.draw(edit, (http, drawn(blue))).asked[0][1]))
            studio.close()
        sent = "editing uses the profile's edit model, then its vendor's, and sends no field the vendor lacks"
        ctx.equal(sent, [(b["model"], b.get("image_size"), "output_format" in b) for b in bodies],
                  [("Qwen/Qwen-Image", "1056x1584", False), ("retouch", None, False),
                   ("Qwen/Qwen-Image-Edit-2509", None, False)])
        ctx.witness(DEFAULTS_E2E + "test_automatic_edit_override_and_vendor_default", sent)
        seen["defaults"] = [b["model"] for b in bodies]
    evidence["routes"] = seen


def own_defaults(ctx, evidence):
    """A profile's drawing defaults are saved and cleared with it, and each hop keeps the ones it began with."""
    options = {"image_edit_model": "retouch", "image_aspect": "portrait", "image_format": "jpeg"}
    green, blue = picture(GREEN), picture(BLUE)
    with Recorder() as http, Recorder("/") as vendor:
        host = f"http://127.0.0.1:{vendor.server.server_port}"
        chat = profile(base(http), "openai_compatible")
        studio = Studio(ctx, "draw-defaults", http, {
            "main": chat, "art": profile(host + "/v1", **options),
            "backup": profile(host + "/v1beta", "gemini", protocol="gemini", image_edit_model="retouch-alt",
                              image_aspect="square", image_format="png")}, ["art", "backup"])
        studio.file("/workspace/sea.png").write_bytes(green)

        settings, token = studio.data / "yuki.toml", "fixture-drawing-defaults-token-0000000000"
        settings.write_text('operator_registry_file="operators.toml"\n' + settings.read_text())
        (studio.data / "operators.toml").write_text(
            f'[[operators]]\nprincipal_id="{uuid.uuid4()}"\ntoken_env="DRAW_DEFAULTS"\n'
            'capabilities=["control.config.file.content.read","control.config.file.mutate"]\n')

        def admin(path, body=None):
            request = Request("http://" + studio.o.svc.address + "/admin/v1/models" + path,
                              data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with urlopen(request, timeout=12) as response:
                return json.load(response)["data"]

        def save(name, change):
            """One edit of the model file over the Admin HTTP API, and the defaults it reads back."""
            view = admin("")
            view["document"]["profiles"][name].update(change)
            admin("/apply", {"request_id": str(uuid.uuid4()), "expected_revision": view["revision"],
                             "document": view["document"]})
            return {key: admin("")["document"]["profiles"][name].get(key) for key in options}

        def written():
            file = tomllib.loads((studio.data / "model_profiles.toml").read_text())["profiles"]["main"]
            return {key: file.get(key) for key in options}

        with studio.o.svc.running(environment={**os.environ, "DRAW_DEFAULTS": token}):
            cleared = dict.fromkeys(options)
            held = [(save("main", change), written()) for change in (options, cleared)]
            kept = "a profile's drawing defaults are saved and cleared, and no vendor is asked"
            ctx.equal(kept, (held, http.wires.empty(), vendor.wires.empty()),
                      ([(options, options), (cleared, cleared)], True, True))
            ctx.witness(DEFAULTS_E2E + "test_http_round_trip_and_clear_image_options", kept)

            studio.open("改图时换了默认值")

            def decline():
                save("backup", options)
                return failed(429, "rate_limit_exceeded")

            native = {"candidates": [{"content": {"parts": [
                {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(blue).decode()}}]}}]}
            got = studio.draw({"prompt": "换成蓝色", "references": [{"path": "/workspace/sea.png", "what": "海"}]},
                              (vendor, decline), (vendor, (native, 0)))
            first, (path, second) = json.loads(got.asked[0][1]), got.asked[1]
            config = json.loads(second)["generationConfig"]
            hops = "each hop of an edit already sent keeps its own defaults"
            ctx.equal(hops, ((first["model"], first["size"], first["output_format"]), path, config["imageConfig"],
                             config["responseFormat"]["image"]["mimeType"], got.shown),
                      (("retouch", "1024x1536", "jpeg"), "/v1beta/models/retouch-alt:generateContent",
                       {"aspectRatio": "1:1"}, "IMAGE_PNG", [blue]))
            recorded = "each hop is recorded under its own editing model"
            ctx.equal(recorded, [row["model"] for row in studio.attempts(got.result)], ["retouch", "retouch-alt"])
            ctx.witness(DEFAULTS_E2E + "test_in_flight_edit_uses_each_hops_original_defaults", hops, recorded)
            studio.close()
    evidence["defaults"] = {"saved": held[0][0]}


def commanded(ctx, evidence):
    """The drawing model chosen, made, edited and reset from chat, by the person's own line or Yuki's `yuki` tool."""
    blue, green = picture(BLUE), picture(GREEN)
    env = {**os.environ, "PRIVATE_DRAW_MODEL": "private-draw-model"}
    with Recorder() as http, Recorder("/") as art:
        address = f"http://127.0.0.1:{art.server.server_port}/v1"
        secret = profile(address, model_env="PRIVATE_DRAW_MODEL")
        del secret["model"]
        studio = Studio(ctx, "draw-commands", http, {
            "main": profile(base(http), "openai_compatible", api_key_env=""), "api": profile(address),
            "backup": profile(address, model="backup-image", capabilities=[]), "secret": secret,
            "subscription": {**profile(address), "oauth_account": "private-plan"}})
        o, file = studio.o, studio.data / "model_profiles.toml"

        def typed(line):
            """One line the person sends, and its reply."""
            event = o.human("/ai admin " + line)
            (payload,), = o.until(lambda: o.rows(
                "SELECT p.payload FROM memory_command_events c JOIN operations p ON p.namespace=c.execution "
                "AND p.operation_id='memory-reply:'||c.event WHERE c.event=?", event))
            return json.loads(payload)["text"]

        def refused(line):
            before = file.read_bytes()
            return typed(line)[:1] != "{" and file.read_bytes() == before

        def yuki(line):
            said = studio.call("yuki", {"command": line})
            return json.loads(said["output"]) if "output" in said else said

        def saved(name):
            return tomllib.loads(file.read_text())["profiles"][name]

        def asked(got):
            return [json.loads(raw) for _, raw in got.asked]

        with o.svc.running(environment=env):
            o.op("person", "set-admin", o.actor, "true")
            typed("model route image_generation auto")
            studio.open("换成备用的画图模型，现在就画海")
            switched = yuki("model route image_generation backup")
            got = studio.draw({"prompt": "蓝色的海"}, (art, drawn(blue)))
            studio.close()
            same = "a drawing model switched in a turn draws in that same turn"
            ctx.equal(same, (switched["change"]["to"], got.result["status"], [b["model"] for b in asked(got)],
                             studio.file(got.result["images"][0]["path"]).read_bytes() == blue, http.wires.empty()),
                      (["backup"], "succeeded", ["backup-image"], True, True))
            ctx.witness(MODEL_E2E + "test_same_turn_switch_reaches_the_real_drawing_request", same)

            typed("model route image_generation main")
            keyless = "a route to a connection without a key is shown as such"
            ctx.equal(keyless, ("without_key" in typed("model image"), "画图：缺少密钥" in typed("status features")),
                      (True, True))
            typed("model route image_generation auto")
            o.op("person", "set-admin", o.actor, "false")
            studio.open("看看画图模型，添一个")
            auto, denied = yuki("model image"), yuki("model add art api canvas image_generation")
            studio.close()
            o.op("person", "set-admin", o.actor, "true")
            member = "a member sees the drawing model and adds none"
            ctx.equal(member, (auto["mode"], auto["profile"], auto["model"] != "vendor-model", len(auto["chain"]),
                               denied["error"]), ("auto", "api", True, 1, "superuser_required"))
            wrong = "a plan login, a superfluous word and a drawing model for chat are refused without a change"
            ctx.equal(wrong, [refused(line) for line in (
                "model image backup", "model add art subscription canvas image_generation",
                "model route image_generation subscription")], [True] * 3)

            studio.open("用现有连接创建一个独立的画图模型")
            yuki("model add art api canvas image_generation")
            still = yuki("model image")
            studio.close()
            made = saved("art")
            created = "a drawing model made from a connection changes neither the route nor the chat"
            ctx.equal(created, (still == auto, made["model"], made["timeout_seconds"], made.get("capabilities"),
                                made.get("search_mode"), refused("model use art")),
                      (True, "canvas", 600.0, [], None, True))
            typed("model route image_generation art backup")
            explicit, shown = json.loads(typed("model image")), json.loads(typed("model show"))
            named = "an explicit drawing route is shown in its order, the same in both views"
            ctx.equal(named, (explicit == shown["image_generation"], explicit["mode"], explicit["profile"],
                              explicit["model"], [row["profile"] for row in explicit["chain"]],
                              shown["main"]["profile"], http.wires.empty(), art.wires.empty()),
                      (True, "explicit", "art", "canvas", ["art", "backup"], "main", True, True))
            studio.open("把画图模型改成 canvas-next，画海")
            yuki("model edit art model canvas-next")
            current = yuki("model image")
            edited = studio.draw({"prompt": "画海"}, (art, drawn(blue)))
            yuki("model route image_generation auto")
            back = yuki("model image")
            reset = studio.draw({"prompt": "海"}, (art, drawn(blue)))
            studio.close()
            follows = "each drawing follows the model as just edited, then the automatic one again"
            ctx.equal(follows, (current["model"], back == auto, [b["model"] for b in asked(edited) + asked(reset)]),
                      ("canvas-next", True, ["canvas-next", auto["model"]]))
            ctx.witness(MODEL_E2E + "test_owner_creates_routes_edits_and_resets_without_switching_chat", keyless, member,
                        wrong, created, named, follows)

            typed("model route image_generation secret")
            bad = "an aspect or format no drawing has is refused and leaves the file as it was"
            ctx.equal(bad, [refused("model edit secret " + line) for line in ("image_aspect wide", "image_format gif")],
                      [True, True])
            studio.open("设画图默认值")
            for field, value in (("image_edit_model", "retouch"), ("image_aspect", "portrait"), ("image_format", "jpeg")):
                yuki(f"model edit secret {field} {value}")
            yuki("model edit main image_aspect landscape")
            studio.close()
            quiet = "changing drawing defaults asks no model"
            ctx.equal(quiet, (http.wires.empty(), art.wires.empty()), (True, True))
        with o.svc.running(environment=env):
            o.op("person", "set-admin", o.actor, "false")
            studio.open("用什么画图")
            shown = yuki("model image")
            studio.close()
            o.op("person", "set-admin", o.actor, "true")
            (row,) = shown["chain"]
            kept = "drawing defaults set from chat survive a restart, and the private model is only called env"
            ctx.equal(kept, (shown["model"], "private-draw-model" in str(shown), row["edit_model"], row["aspect"],
                             row["format"]), ("env", False, "retouch", "portrait", "jpeg"))
            typed("model unset secret image_edit_model")
            gone = "edit_model" not in typed("model image")
            typed("undo")
            undone = "a default removed from chat is back after undo"
            ctx.equal(undone, (gone, json.loads(typed("model image")) == shown), (True, True))
            studio.file("/workspace/sea.png").write_bytes(green)
            edit = {"prompt": "换成蓝色", "references": [{"path": "/workspace/sea.png", "what": "海"}]}
            studio.open("画图")
            bodies, formats, runs = [], [], []
            for args in ({"prompt": "海"}, {**edit, "format": "webp", "aspect": "landscape"}, edit):
                got = studio.draw(args, (art, drawn(blue)))
                bodies += [(b["model"], b["size"], b["output_format"]) for b in asked(got)]
                formats.append(got.result["images"][0]["format"])
                runs += [r["model"] for r in studio.attempts(got.result)]
            studio.close()
            used = "each drawing uses the defaults, what its call names comes before them, and is recorded so"
            ctx.equal(used, (bodies, formats, runs),
                      ([("private-draw-model", "1024x1536", "jpeg"), ("retouch", "1536x1024", "webp"),
                        ("retouch", "1024x1536", "jpeg")], ["png"] * 3, [b[0] for b in bodies]))
            ctx.witness(DEFAULTS_E2E + "test_chat_controls_for_drawing_are_durable_and_reversible", bad, quiet, kept,
                        undone, used)
        views = []
        for route, alias in ((["missing"], "DRAW_FIXTURE_KEY"), (["missing", "secret"], "DRAW_FIXTURE_KEY"),
                             (None, "MISSING_DRAW_KEY")):
            studio.profiles({"main": profile(base(http), "openai_compatible", api_key_env=""),
                             "missing": profile(address, api_key_env="MISSING_DRAW_KEY"),
                             "secret": {**secret, "api_key_env": alias},
                             "subscription": {**profile(address), "oauth_account": "private-plan", "api_key_env": alias}}, route)
            with o.svc.running(environment=env):
                views.append(json.loads(typed("model image")))
        absent, spared, none = views
        lacking = "a drawing route whose key is missing is shown as such, and the next one draws"
        ctx.equal(lacking, (absent["profile"], bool(absent["reason"]), [row["status"] for row in absent["chain"]],
                            spared["profile"], spared["model"], [(row["profile"], row["status"]) for row in spared["chain"]]),
                  (None, True, ["missing_key"], "secret", "env", [("missing", "missing_key"), ("secret", "configured")]))
        unkeyed = "without a route and without a key no drawing model is chosen, and the reason is given"
        ctx.equal(unkeyed, (none["mode"], none["profile"], bool(none["reason"])), ("auto", None, True))
        closed = "no such view holds a key, its variable, an account, an address or a private model, or asks a vendor"
        ctx.equal(closed, ([word for word in ("draw-key-synthetic", "MISSING_DRAW_KEY", "private-plan", "private-draw-model",
                                             address) if word in str(views)], art.wires.empty()), ([], True))
        ctx.witness(MODEL_E2E + "test_missing_key_and_private_model_are_reported_without_disclosure", lacking, unkeyed,
                    closed)
        evidence["commands"] = {"auto": auto, "explicit": explicit, "requests": bodies}


def in_flight(ctx, evidence):
    """A drawing keeps the route it began with; a cancelled one is paid, kept and never told; one cut by a
    crash stays unknown and is never drawn again."""
    blue = picture(BLUE)
    with Recorder() as http, Recorder("/v1/images/generations") as art:
        studio = Studio(ctx, "draw-in-flight", http, {
            "main": profile(base(http), "openai_compatible"), "api": profile(base(art)),
            "backup": profile(base(art), model="backup-image", capabilities=[])}, ["api", "backup"])
        with studio.o.svc.running():
            studio.open("换备用模型")

            def reload():
                view = studio.o.op("profiles", "read")
                view["document"]["profiles"]["backup"]["model"] = "next-time"
                studio.o.svc.command("operator", "profiles", "apply", json.dumps(
                    {"request_id": str(uuid.uuid4()), "expected_revision": view["revision"],
                     "document": view["document"]}), name="command operator profiles apply <next backup> succeeds")
                return failed(429, "rate_limit_exceeded")

            got = studio.draw({"prompt": "蓝色"}, (art, reload), (art, drawn(blue)))
            kept = "a drawing already sent keeps the backup it began with"
            ctx.equal(kept, (got.result.get("status"), [json.loads(raw)["model"] for _, raw in got.asked]),
                      ("succeeded", ["vendor-model", "backup-image"]))
            later = studio.draw({"prompt": "蓝色"}, (art, failed(429, "rate_limit_exceeded")), (art, drawn(blue)))
            after = "the next drawing uses the backup saved meanwhile"
            ctx.equal(after, [json.loads(raw)["model"] for _, raw in later.asked], ["vendor-model", "next-time"])
            ctx.witness(MODEL_E2E + "test_in_flight_draw_keeps_the_original_backup_after_reload", kept, after)
            studio.close()

            studio.open("画到一半取消")
            reply(studio.answer, calls=[call("draw-cancelled", "draw", {"prompt": "一片海"})])
            _, _, q = art.wires.get(timeout=12)
            studio.o.svc.command("operator", "model", "cancel", studio.execution(),
                                 name="command operator model cancel <drawing turn> succeeds")
            q.put(drawn(blue))
            run = studio.o.until(lambda: studio.o.rows(
                "SELECT d.id,d.result FROM drawings d WHERE d.execution=? AND d.state='succeeded'", studio.execution()))[0]
            path = json.loads(run[1])["images"][0]["path"]
            (row,) = studio.attempts({"id": run[0]})
            ctx.equal("a cancelled drawing is paid once, counted and kept",
                      (row["usage"]["total"], studio.file(path).read_bytes() == blue, art.wires.empty()),
                      (120, True, True))
            time.sleep(0.5)
            ctx.check("a cancelled drawing is told to nobody", http.wires.empty())
            cancelled = studio.event, path

        # The process dies with the request at the vendor.
        svc = studio.o.svc
        server = subprocess.Popen([*svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True)
        try:
            ctx.equal("the owner that will die is ready", json.loads(server.stdout.readline())["status"], "ready")
            studio.open("画到一半断电")
            reply(studio.answer, calls=[call("draw-killed", "draw", {"prompt": "一片海"})])
            _, _, q = art.wires.get(timeout=12)
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()
        q.put(drawn(blue))
        with svc.running():
            studio.body, studio.answer = studio.o.wire(http)
            told = answer_of(studio.body, "draw-killed")
            again = studio.call("read_command", {"id": told["id"]}, "read-killed")
            unknown = "a drawing cut by a crash is told as unknown, now and when read again"
            ctx.equal(unknown, (told.get("error"), again.get("error"), "可能已经画好" in again["message"]),
                      ("draw_outcome_unknown", "draw_outcome_unknown", True))
            once = "a drawing cut by a crash is never sent again"
            ctx.equal(once, (art.wires.empty(), [r["state"] for r in studio.attempts(told)]), (True, ["unknown"]))
            ctx.witness(E2E + "test_a_restart_in_the_middle_is_unknown_and_never_drawn_again", unknown, once)
            studio.close()

        # The process dies after the picture was paid and shown, before the model said anything to it.
        server = subprocess.Popen([*svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True)
        try:
            ctx.equal("the owner that will die again is ready", json.loads(server.stdout.readline())["status"], "ready")
            studio.open("画好以后断电")
            got = studio.draw({"prompt": "一片海"}, (art, drawn(blue)))
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()
        reply(studio.answer, "lost")
        before, files = studio.requests(), sorted((studio.workspace / "drawings").iterdir())
        with svc.running():
            studio.body, studio.answer = studio.o.wire(http)
            again = answer_of(studio.body, f"draw-{studio.calls}")
            same = "a drawing already paid is read again after a crash, not drawn again"
            ctx.equal(same,
                      (again["id"], shown(studio.body, f"draw-{studio.calls}"), art.wires.empty(), studio.requests(),
                       sorted((studio.workspace / "drawings").iterdir())),
                      (got.result["id"], [blue], True, before, files))
            ctx.witness(E2E + "test_the_same_call_twice_pays_once", same)
            studio.close()

            # The files belong to what asked for them, whichever process drew them. One Yuki changed since is hers.
            studio.file(cancelled[1]).write_bytes(picture(GREEN))
            path = again["images"][0]["path"]
            for event in (cancelled[0], studio.event):
                studio.o.op("privacy", "erase", f"drawn-for-{event}", studio.o.actor, json.dumps([event]),
                            name="erase a message that asked for a drawing")
            studio.o.until(lambda: not studio.o.rows("SELECT 1 FROM drawing_files WHERE doomed"))
            ctx.equal("a forgotten message takes its drawing out of the workspace, and nothing Yuki wrote over one",
                      (studio.file(path).exists(), studio.file(cancelled[1]).read_bytes() == picture(GREEN)), (False, True))
        evidence["in_flight"] = {"cancelled": row, "killed": told["error"]}


PROMPT = "一只猫"
EDIT = f"参考图按顺序：\n第1张：原图\n第2张：帽子\n\n{PROMPT}"
DATA = "data:image/jpeg;base64,<jpeg>"
B64 = {"response_format": "b64_json"}


def many(key):
    return [{key: DATA}, {key: DATA}]


def gemini(prompt, ratio, references=0, **image):
    part = {"inlineData": {"mimeType": "image/jpeg", "data": "<jpeg>"}}
    return {"contents": [{"role": "user", "parts": [{"text": prompt}, *[part] * references]}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"],
                                 "imageConfig": {"aspectRatio": ratio, **image}}}


def as_png(body):
    body["generationConfig"]["responseFormat"] = {"image": {"mimeType": "IMAGE_PNG"}}
    return body


# provider: (its preset's path, the model a route must name, a landscape PNG from text, a portrait PNG from two
# references or None), as upstream sends them.
VENDOR_REQUESTS = {
    "openai": ("/v1", None,
               {"model": "gpt-image-2.6-flare", "prompt": PROMPT, "size": "1536x1024", "output_format": "png",
                "background": "opaque"},
               {"path": "images/edits", "model": "gpt-image-2.6-flare", "prompt": EDIT, "size": "1024x1536",
                "output_format": "png", "background": "opaque", "images": many("image_url")}),
    "azure_openai": ("/openai/v1", "my-deployment",
                     {"model": "my-deployment", "prompt": PROMPT, "size": "1536x1024", "output_format": "png"},
                     {"path": "images/edits", "multipart": {
                         "model": "my-deployment", "prompt": EDIT, "size": "1024x1536", "output_format": "png",
                         "image[]": ["1.jpg image/jpeg", "2.jpg image/jpeg"]}}),
    "qwen": ("/compatible-mode/v1", None,
             {"model": "qwen-image-3.0-pro", "prompt": PROMPT, "size": "1536x1024", **B64},
             {"path": "images/generations", "model": "qwen-image-3.0-pro", "prompt": EDIT, "size": "1024x1536", **B64,
              "image": [DATA, DATA]}),
    "zhipu": ("/api/paas/v4", None, {"model": "glm-image", "prompt": PROMPT, "size": "1568x1056"}, None),
    "doubao": ("/api/v3", None,
               {"model": "doubao-seedream-5-5-261028", "prompt": PROMPT, "size": "2496x1664", "output_format": "png",
                "background": "opaque", **B64},
               {"path": "images/generations", "model": "doubao-seedream-5-5-261028", "prompt": EDIT,
                "size": "1664x2496", "output_format": "png", "background": "opaque", **B64, "image": [DATA, DATA]}),
    "minimax": ("/v1", None,
                {"model": "MiniMax-H3-Image", "prompt": PROMPT, "aspect_ratio": "3:2", "area": "2K",
                 "output_format": "png", **B64},
                {"path": "images/edits", "model": "MiniMax-H3-Image", "prompt": EDIT, "aspect_ratio": "2:3",
                 "area": "2K", "output_format": "png", **B64, "images": many("image_url")}),
    "openrouter": ("/api/v1", None,
                   {"model": "openai/gpt-image-2.6-flare", "prompt": PROMPT, "aspect_ratio": "3:2",
                    "output_format": "png", "background": "opaque"},
                   {"path": "images/generations", "model": "openai/gpt-image-2.6-flare", "prompt": EDIT,
                    "aspect_ratio": "2:3", "output_format": "png", "background": "opaque",
                    "input_references": [{"type": "image_url", "image_url": {"url": DATA}}] * 2}),
    "siliconflow": ("/v1", None, {"model": "Qwen/Qwen-Image", "prompt": PROMPT, "image_size": "1584x1056"},
                    {"path": "images/generations", "model": "Qwen/Qwen-Image-Edit-2509", "prompt": EDIT,
                     "images": many("url")}),
    "xai": ("/v1", None, {"model": "grok-imagine-image-2.0", "prompt": PROMPT, "aspect_ratio": "3:2", **B64},
            {"path": "images/edits", "model": "grok-imagine-image-2.0", "prompt": EDIT, "aspect_ratio": "2:3", **B64,
             "images": many("url")}),
    "gemini": ("/v1beta", None, as_png(gemini(PROMPT, "3:2", background="OPAQUE")),
               {"path": "models/gemini-nano-banana-3:generateContent",
                **as_png(gemini(EDIT, "2:3", 2, background="OPAQUE"))}),
    "vertex": ("/v1/publishers/google", "my-image-model", gemini(PROMPT, "3:2"),
               {"path": "models/my-image-model:generateContent", **gemini(EDIT, "2:3", 2)}),
    "relay": ("/v1", "my-image-model", {"model": "my-image-model", "prompt": PROMPT, "size": "1536x1024"},
              {"path": "images/edits", "model": "my-image-model", "prompt": EDIT, "size": "1024x1536",
               "images": many("image_url")}),
}
# Published error answers by provider: {case: (answer, how it is read)}.
VENDOR_ERRORS = {
    "openai": {"refused": (failed(400, "moderation_blocked", type="image_generation_user_error"), "content_refused"),
               "spend_limit": (failed(429, "project_spend_limit_exceeded"), "quota_exhausted"),
               "slow_down": (failed(429, "slow_down"), "rate_limited"),
               "no_model": (failed(404, "model_not_found"), "model_unavailable")},
    "azure_openai": {"refused": (failed(400, "contentFilter"), "content_refused"),
                     "no_deployment": (failed(404, "DeploymentNotFound"), "model_unavailable")},
    "qwen": {"refused": (failed(400, "DataInspectionFailed"), "content_refused"),
             "arrears": (failed(400, "Arrearage"), "quota_exhausted"),
             "free_tier": (failed(403, "AllocationQuota.FreeTierOnly"), "quota_exhausted"),
             "not_bought": (failed(403, "AccessDenied.Unpurchased"), "model_not_activated"),
             "not_activated": (failed(400, "invalid_parameter_error", "The product is not activated, please check"),
                               "request_refused"),
             "rate": (failed(429, "Throttling.RateQuota"), "rate_limited"),
             "quota": (failed(429, "Throttling.AllocationQuota"), "quota_exhausted")},
    "zhipu": {"refused": (failed(400, "1301"), "content_refused"), "arrears": (failed(429, "1113"), "quota_exhausted"),
              "rate": (failed(429, "1302"), "rate_limited"), "no_model": (failed(400, "1211"), "model_unavailable"),
              "no_access": (failed(403, "1220"), "model_not_activated")},
    "doubao": {"refused_text": (failed(400, "InputTextSensitiveContentDetected.PolicyViolation"), "content_refused"),
               "refused_output": (answered(200, {"data": [{"error": {"code": "OutputImageSensitiveContentDetected"}}]}),
                                  "content_refused"),
               "overdue": (failed(403, "AccountOverdueError"), "quota_exhausted"),
               "rate": (failed(429, "ModelAccountIpmRateLimitExceeded"), "rate_limited"),
               "not_open": (failed(404, "ModelNotOpen"), "model_not_activated"),
               "no_model": (failed(404, "InvalidEndpointOrModel.NotFound"), "model_unavailable")},
    "minimax": {"refused": (failed(422, "1026"), "content_refused"),
                "refused_in_200": (answered(200, {"data": [{"error": {"code": "1027", "message": "output is sensitive"}}]}),
                                   "content_refused"),
                "code_in_message": (failed(422, "unprocessable", "input new_sensitive (1026)"), "request_refused"),
                "balance": (failed(402, "1008"), "quota_exhausted"),
                "plan": (failed(402, "2068"), "model_not_activated"), "rate": (failed(429, "1002"), "rate_limited")},
    "openrouter": {"refused": (failed(403, 403, metadata={"error_type": "content_policy_violation"}), "content_refused"),
                   "key_limit": (failed(403, 403, metadata={"limit_source": "openrouter_key_limit"}), "quota_exhausted"),
                   "credits": (failed(402, 402), "quota_exhausted"),
                   "timeout": (failed(524, 524), "draw_outcome_unknown"),
                   "overloaded": (failed(529, 529), "provider_overloaded")},
    "siliconflow": {"no_model": (answered(400, {"code": 20012, "message": "Model does not exist"}), "model_unavailable"),
                    "arrears": (answered(402, {"code": 30001, "message": "balance"}), "quota_exhausted"),
                    "real_name": (answered(403, {"code": 30011, "message": "verify"}), "key_rejected"),
                    "busy": (answered(503, {"code": 50505, "message": "overloaded"}), "provider_overloaded")},
    "xai": {"wrong_key": (answered(400, {"code": "invalid argument", "error": "Incorrect API key provided"}),
                          "request_refused"),
            "slow_down": (failed(429, "slow_down"), "rate_limited")},
    "gemini": {"blocked_prompt": (answered(200, {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}),
                                  "content_refused"),
               "blocked_image": (answered(200, {"candidates": [{"finishReason": "IMAGE_SAFETY", "content": {}}]}),
                                 "content_refused"),
               "only_text": (answered(200, {"candidates": [{"finishReason": "NO_IMAGE",
                                                            "content": {"parts": [{"text": "嗯"}]}}]}), "no_image"),
               "quota": (failed(429, 429, status="RESOURCE_EXHAUSTED"), "rate_limited"),
               "no_model": (failed(404, 404, status="NOT_FOUND"), "model_unavailable"),
               "wrong_key": (failed(400, 400, "API key not valid. Please pass a valid API key."), "request_refused"),
               "region": (failed(400, 400, "User location is not supported", status="FAILED_PRECONDITION"),
                          "request_refused")},
}


def readable(path, raw, root):
    """One request as upstream's table writes it: its path below the configured address, its pictures elided."""
    if raw.startswith(b"--"):
        parts = {}
        for name, filename, kind, value in re.findall(
                rb'name="([^"]+)"(?:; filename="([^"]+)"\r\nContent-Type: ([^\r]+))?\r\n\r\n(.*?)\r\n--', raw, re.DOTALL):
            if filename:
                parts.setdefault(name.decode(), []).append(f"{filename.decode()} {kind.decode()}")
            else:
                parts[name.decode()] = value.decode()
        body = {"multipart": parts}
    else:
        text = re.sub(r"(data:image/jpeg;base64,)[^\"]+", r"\1<jpeg>", json.dumps(json.loads(raw)))
        body = json.loads(re.sub(r'("data": ")/9j/[^"]+', r"\1<jpeg>", text))
    return {"path": path.removeprefix(root + "/"), **body}


def vendors(ctx, evidence):
    """Every vendor is sent its own documented request, and its published errors are read for what they are."""
    blue = picture(BLUE)
    native = ({"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "draft", "thought": True},
        {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(blue).decode()}}]}}],
        "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 1300}}, 0)
    seen = {}
    with Recorder() as chat, Recorder("/") as vendor:
        main = profile(base(chat), "openai_compatible")
        studio = Studio(ctx, "draw-vendors", chat, {"main": main})
        studio.file("/workspace/a.png").write_bytes(picture(RED))
        studio.file("/workspace/b.webp").write_bytes(WEBP)
        pair = [{"what": "原图", "path": "/workspace/a.png"}, {"what": "帽子", "path": "/workspace/b.webp"}]
        for provider, (root, named, text, edit) in VENDOR_REQUESTS.items():
            speaks = provider in ("gemini", "vertex")
            art = profile(f"http://127.0.0.1:{vendor.server.server_port}{root}",
                          {"vertex": "gemini", "relay": "openai_compatible"}.get(provider, provider),
                          named or "chat-model", protocol="gemini" if speaks else "chat_completions")
            studio.profiles({"main": main, "art": art}, ["art"] if named else None)
            picture_answer = native if speaks else drawn(blue)
            with studio.o.svc.running():
                studio.open("供应商 " + provider)
                made = studio.draw({"prompt": PROMPT, "aspect": "landscape", "format": "png"}, (vendor, picture_answer))
                keys = vendor.header_shapes[-1]
                wanted = {"prompt": PROMPT, "aspect": "portrait", "format": "png", "references": pair}
                edited = studio.draw(wanted, *([(vendor, picture_answer)] if edit else []))
                requests = [readable(*request, root) for request in made.asked + edited.asked]
                seen[provider] = requests
                path = (f"models/{named or 'gemini-nano-banana-3'}:generateContent" if speaks
                        else "images/generations")
                sent = f"{provider} is sent its documented drawing request and shows its picture"
                ctx.equal(sent, (requests[0], made.shown), ({"path": path, **text}, [blue]))
                auth = f"{provider} is given its key the way it documents"
                ctx.equal(auth, (keys["bearer"], keys.get("google_key", False)), (not speaks, speaks))
                changed = f"{provider} is sent its documented editing request, or refused before any"
                if edit:
                    ctx.equal(changed, (requests[1:], edited.shown), ([edit], [blue]))
                else:
                    ctx.equal(changed, (requests[1:], edited.result.get("error")), ([], "too_many_references"))
                ctx.witness(f"{VENDORS}test_each_provider_gets_its_own_documented_request[{provider}]",
                            sent, auth, changed)
                errors = VENDOR_ERRORS.get(provider, {})
                if errors:
                    read, asked = {}, 0
                    for case, (answer, _) in errors.items():
                        got = studio.draw({"prompt": PROMPT}, (vendor, answer))
                        read[case], asked = got.result.get("error"), asked + len(got.asked)
                    named_as = f"each published {provider} error is named for what it is"
                    ctx.equal(named_as, read, {case: expected for case, (_, expected) in errors.items()})
                    unretried = f"no published {provider} error is sent again"
                    ctx.equal(unretried, (asked, vendor.wires.empty()), (len(errors), True))
                    ctx.witness(f"{VENDORS}test_each_published_error_is_named_for_what_it_is[{provider}]",
                                named_as, unretried)
                studio.close()
    evidence["vendors"] = seen


def accounting(ctx):
    """The paid side, for the card that owns physical attempts."""
    evidence = {}
    for scene in (failures, references, routes, own_defaults, commanded, in_flight, vendors, spent, addresses):
        scene(ctx, evidence)
    ctx.write("drawing-attempts.json", evidence)


def delivery(ctx, ack, expect):
    """A drawing is looked at, then sent through a stand-in for the SnowLuma gateway; no QQ is involved."""
    blue = picture(BLUE)
    with Recorder() as http, Recorder("/v1/images/generations", patience=60) as art:
        studio = Studio(ctx, "draw-delivery", http, {
            "main": profile(base(http), "openai_compatible"), "art": profile(base(art))}, schema=66)
        o = studio.o
        settings = studio.data / "yuki.toml"
        settings.write_text(settings.read_text() + '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n'
                            '"820"="open"\n[[qq.bots]]\nself_id="100"\nstage=' + json.dumps(o.bot["assignment"])
                            + '\ntoken_env="DRAW_QQ_KEY"\n')
        native = iter(range(82001, 82999))

        def say(peer, segments, group=False):
            """A message through the gateway; returns its event."""
            mid = next(native)
            frame = {"self_id": 100, "user_id": 200, "post_type": "message", "message_id": mid,
                     "time": 1_700_000_000 + mid, "sender": {"nickname": "Alice"}, "message": segments,
                     "message_type": "group" if group else "private", "sub_type": "normal" if group else "friend"}
            if group:
                frame["group_id"] = 820
                frame["message"] = [{"type": "at", "data": {"qq": "100"}}, *segments]
            peer.send(frame)
            return o.until(lambda: o.rows("SELECT event_id FROM event_locators WHERE native_id=?", str(mid)))[0][0]

        def text(value):
            return [{"type": "text", "data": {"text": value}}]

        def ask(peer, value, group=False):
            studio.event = say(peer, text(value), group)
            studio.body, studio.answer = o.wire(http)

        def send_drawn(peer, result, words="画好了", group=False):
            """Sends a drawing by its path; returns the message segments the gateway was given."""
            reply(studio.answer, calls=[call(f"send-{result['id'][:8]}", "send",
                                             {"text": words, "file": {"path": result["images"][0]["path"]}})])
            action, segments = "send_group_msg" if group else "send_private_msg", []
            for _ in range(2):
                frame = expect(peer, action)
                ack(peer, frame, {"message_id": next(native)})
                segments += frame["params"]["message"]
            studio.body, studio.answer = o.wire(http)
            return segments

        encoded = "base64://" + base64.b64encode(blue).decode()
        with o.svc.running(environment={**os.environ, "DRAW_QQ_KEY": "draw-gateway-synthetic"}), closing(
                Peer(o.svc.address, "100", "draw-gateway-synthetic")) as peer:
            o.until(lambda: o.op("qq", "status", "100")["online"])
            ask(peer, "画一张海")
            got = studio.draw({"prompt": "一片蓝色的海", "aspect": "landscape"}, (art, drawn(blue)))
            first = "Yuki sees her drawing before anybody receives it"
            ctx.equal(first, (got.shown, o.rows("SELECT count(*) FROM social_outbound")), ([blue], [(0,)]))
            stored = "the drawing is stored as the vendor drew it"
            ctx.check(stored, studio.file(got.result["images"][0]["path"]).read_bytes() == blue)
            segments = send_drawn(peer, got.result)
            sent = "the drawing she chose reaches the gateway stand-in as a picture"
            ctx.equal(sent, [s["type"] for s in segments], ["text", "image"])
            ctx.check("the gateway stand-in receives the drawn bytes", encoded in json.dumps(segments))
            (row,) = studio.attempts(got.result)
            paid = "the drawing is one counted request at the vendor's own model"
            ctx.equal(paid, (row["model"], row["usage"]["input"], row["usage"]["output"], row["usage"]["total"]),
                      ("gpt-image-2.6-flare", 20, 100, 120))
            studio.close()
            time.sleep(0.5)
            quiet = "the turn that saw its drawing is not woken again"
            ctx.check(quiet, http.wires.empty())
            ctx.witness(E2E + "test_she_draws_looks_and_sends", first, stored, sent, paid, quiet)

            # Two references in order: a wide PNG from the chat, and a GIF whose name says PNG.
            wide = picture(RED, (3000, 400))
            posted = say(peer, [{"type": "image", "data": {"file": "draw-cat"}}])
            _, answer = o.wire(http)
            reply(answer, "")
            o.finished(posted)
            studio.file("/workspace/hat.png").write_bytes(GIF)
            ask(peer, "把帽子给猫戴上")
            wish = "把第2张图的帽子戴到第1张图的猫头上，其他都不变"
            reply(studio.answer, calls=[call("draw-edit", "draw", {"prompt": wish, "references": [
                {"what": "要改的猫的照片", "event_id": posted, "attachment": 0},
                {"what": "帽子", "path": "/workspace/hat.png"}]})])
            lookup = expect(peer, "get_image")
            ack(peer, lookup, {"base64": base64.b64encode(wide).decode()})
            path, raw, q = art.wires.get(timeout=12)
            q.put(drawn(blue))
            studio.body, studio.answer = o.wire(http)
            body = json.loads(raw)
            order = "references are sent as JPEG in the order given, each described and none named by account or path"
            ctx.equal(order, (path, [jpeg_size(item) for item in inline(body)], body["prompt"], sorted(body)),
                      ("/v1/images/edits", [(3000, 400), (8, 6)],
                       "参考图按顺序：\n第1张：要改的猫的照片\n第2张：帽子\n\n" + wish,
                       ["background", "images", "model", "prompt"]))
            edited = "the edited picture is shown to Yuki"
            ctx.equal(edited, shown(studio.body, "draw-edit"), [blue])
            ctx.witness(E2E + "test_editing_with_two_references_in_order", order, edited)
            studio.close()

            before, pictures = studio.requests(), 0
            for n in range(6):
                ask(peer, f"画一张 {n}", group=True)
                got = studio.draw({"prompt": f"第{n}张"}, (art, drawn(blue)))
                pictures += [s["type"] for s in send_drawn(peer, got.result, "好了", group=True)].count("image")
                studio.close()
            often = "somebody who is no administrator draws and receives six times in a group"
            ctx.equal(often, (o.rows("SELECT count(*) FROM persons WHERE admin"), studio.requests() - before, pictures),
                      ([(0,)], 6, 6))
            ctx.witness(E2E + "test_anybody_in_a_group_draws_as_often_as_they_like", often)

            long_drawing(ctx, studio, art, peer, blue, say, ask, text, ack, expect, send_drawn)
    return {"gateway": "synthetic stand-in for SnowLuma", "group_pictures": pictures}


def long_drawing(ctx, studio, art, peer, blue, say, ask, text, ack, expect, send_drawn):
    """Past the call's own 30 seconds the drawing goes on: other chats are answered, it cannot be stopped, and
    the task that waits for it is woken with the picture."""
    o, http = studio.o, studio.chat
    ask(peer, "慢慢画一片海")
    studio.call("manage_task", {"action": "start", "goal": "画一片海"}, "long-start")
    reply(studio.answer, calls=[call("long-draw", "draw", {"prompt": "一片海"})])
    _, _, slow = art.wires.get(timeout=12)
    other = say(peer, text("群里的问题"), group=True)
    _, answer = o.wire(http)
    reply(answer, calls=[call("group-send", "send", {"text": "群里的回答"})])
    frame = expect(peer, "send_group_msg")
    ack(peer, frame, {"message_id": 82999})
    _, answer = o.wire(http)
    reply(answer, "done")
    o.finished(other)
    others = "another chat is answered while a drawing is still running"
    ctx.equal(others, (frame["params"]["message"][-1]["data"]["text"], studio.o.rows(
        "SELECT state FROM drawings ORDER BY rowid DESC LIMIT 1")), ("群里的回答", [("running",)]))
    # A second task draws beside it, in the group, and will be cancelled while it waits.
    dropped = say(peer, text("群里也画一片海"), group=True)
    _, answer = o.wire(http)
    reply(answer, calls=[call("drop-start", "manage_task", {"action": "start", "goal": "画一片海"})])
    _, answer = o.wire(http)
    reply(answer, calls=[call("drop-draw", "draw", {"prompt": "一片海"})])
    _, _, dropping = art.wires.get(timeout=12)
    studio.body, studio.answer = o.wire(http, 45)
    running = answer_of(studio.body, "long-draw")
    body, answer = o.wire(http, 20)
    run = answer_of(body, "drop-draw")
    reply(answer, calls=[call("drop-wait", "wait", {"for": [{"run": run["id"]}]})])
    waits = "SELECT w.work FROM work_waits w JOIN work_wait_terms t ON t.wait=w.id WHERE w.state='armed' AND t.target=?"
    ((work,),) = o.until(lambda: o.rows(waits, run["id"]))
    ((revision,),) = o.rows("SELECT revision FROM personal_work_revisions WHERE work=?", work)
    o.op("control", "write", "work.cancel", json.dumps(
        {"request_id": str(uuid.uuid4()), "id": work, "expected_revision": revision}), name="cancel the waiting task")
    dropping.put(drawn(blue))
    kept = json.loads(o.until(lambda: o.rows("SELECT result FROM drawings WHERE id=? AND state='succeeded'",
                                             run["id"]))[0][0])
    time.sleep(2.5)
    nobody = "a cancelled task's drawing is paid once, counted and kept, and nobody receives it"
    ctx.equal(nobody, (o.rows("SELECT status FROM work_nodes WHERE id=?", work),
                       [(row["state"], row["usage"]["total"]) for row in studio.attempts(run)],
                       studio.file(kept["images"][0]["path"]).read_bytes() == blue, http.wires.empty(),
                       o.rows("SELECT count(*) FROM social_plans p JOIN executions x ON x.id=p.namespace "
                              "WHERE x.source=?", dropped)), ([("cancelled",)], [("response", 120)], True, True, [(0,)]))
    ctx.witness(E2E + "test_a_cancelled_task_sends_nothing", nobody)
    began = "a drawing slower than its call hands back an id"
    ctx.equal(began, (running.get("status"), bool(running.get("id")), shown(studio.body, "long-draw")),
              ("running", True, []))
    stopped = studio.call("control_command", {"id": running["id"], "action": "cancel"}, "long-stop")
    refused = "a drawing cannot be stopped, and says it is still paid for"
    ctx.equal(refused, (stopped.get("ok"), "不能撤回" in stopped.get("message", "")), (False, True))
    reply(studio.answer, calls=[call("long-wait", "wait", {"for": [{"run": running["id"]}]})])
    o.until(lambda: o.rows("SELECT 1 FROM work_waits w JOIN work_wait_terms t ON t.wait=w.id "
                           "WHERE w.state='armed' AND t.target=?", running["id"]))
    ctx.check("a task waiting for a running drawing is not woken early", http.wires.empty())
    slow.put(drawn(blue))
    studio.body, studio.answer = o.wire(http)
    result = studio.call("read_command", {"id": running["id"], "wait_seconds": 10}, "long-read")
    woken = "the finished drawing wakes the task that waits for it, which reads the picture"
    ctx.equal(woken, (result.get("status"), shown(studio.body, "long-read")), ("succeeded", [blue]))
    segments = send_drawn(peer, result)
    (row,) = studio.attempts(running)
    once = "the long drawing is sent as a picture and paid once"
    ctx.equal(once, (segments[-1]["type"], row["state"], row["usage"]["total"], art.wires.empty()),
              ("image", "response", 120, True))
    reply(studio.answer, "done")
    ctx.witness(E2E + "test_a_long_drawing_leaves_other_chats_alone", others, began, woken, once)
    ctx.witness(E2E + "test_a_drawing_cannot_be_stopped_and_says_so", began, refused, woken)
