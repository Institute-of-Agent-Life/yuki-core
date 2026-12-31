"""What a tool result tells the model under contract 42: business data on success, or
{ok: false, error, message}, with status "unknown" when the effect may have happened."""
import json
from pathlib import Path

CONTRACT = Path(__file__).resolve().parents[2] / "src/tools/contract-42.json"


def state(payload):
    """The receipt state a model-visible tool result stands for. Success is business data: no
    result, an empty one, or an old receipt that says it failed is never read as confirmed."""
    if not isinstance(payload, dict) or not payload:
        return "malformed"
    if payload.get("ok") is False:
        return "unknown" if payload.get("status") == "unknown" else "failed"
    if payload.get("state") in ("intent", "dispatched", "failed", "unknown"):
        return "receipt:" + payload["state"]
    return "confirmed"


def settled(owner, call_id, payload):
    """state(payload), held against the operation the latest call with this ID became: the model's
    result and the persisted operation must agree, and a confirmed operation must hold a result."""
    rows = owner.rows(
        "SELECT o.state,o.result IS NOT NULL FROM model_tool_intents i JOIN operations o"
        " ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.call_id=?"
        " ORDER BY i.rowid DESC LIMIT 1", call_id)
    persisted = rows[0][0] if rows and (rows[0][0] != "confirmed" or rows[0][1]) else None
    shown = state(payload)
    return shown if shown == persisted else shown + " shown, " + str(persisted) + " persisted"


def receipt(payload):
    """A case written against receipts reads a contract-42 result through this view: the state the
    result stands for, and the result itself."""
    return {"state": state(payload), "result": payload}


def declaration(name):
    """The wire function contract 42 pins for one built-in tool."""
    tool = next(t for t in json.loads(CONTRACT.read_text(encoding="utf-8"))["tools"] if t["name"] == name)
    return {"name": tool["name"], "description": tool["description"], "parameters": tool["parameters"]}


def data(value):
    """A backend result as the model sees it: null fields are left out."""
    return {k: v for k, v in value.items() if v is not None}


def send_args(args):
    """An old send call's arguments as contract 42 spells them: the file in file{}, as_file for a
    file kind, reply_to and sticker for the quoted event and the emoji."""
    out = {k: v for k, v in args.items() if k in ("text", "target", "file", "as_file", "sticker", "reply_to")}
    file = {k: args[k] for k in ("artifact_id", "name") if k in args}
    if file:
        out["file"] = file
    if args.get("attachment_kind") == "file":
        out["as_file"] = True
    if "reply_to_event_id" in args:
        out["reply_to"] = args["reply_to_event_id"]
    if "emoji" in args:
        out["sticker"] = args["emoji"]
    return out


def operation(owner, call_id):
    """The operation a model call became, by its call ID."""
    return owner.rows("SELECT operation_id FROM model_tool_intents WHERE call_id=?", call_id)[0][0]


def space(owner, event):
    """The space_id contract 42 gives the group an event arrived in."""
    return owner.rows(
        "SELECT s.id FROM events e JOIN entries d ON d.id=e.entry_id"
        " JOIN contact_spaces s ON (d.space=s.space_key OR lower(d.space)=s.id) WHERE e.id=?",
        event,
    )[0][0]


def effect(owner, execution, call_id):
    """The operation a model call became inside one execution."""
    return owner.rows(
        "SELECT operation_id FROM model_tool_intents WHERE execution=? AND call_id=?",
        execution,
        call_id,
    )[0][0]


CODE = set("abcdefghijklmnopqrstuvwxyz0123456789_")


def payload(receipt):
    """The result contract 42 hands the model for a stored core receipt, as tools::contract
    makes it: business data without nulls, or one failure shape."""
    result = receipt.get("result")
    if receipt.get("state") == "confirmed":
        if isinstance(result, dict):
            data = {k: v for k, v in result.items() if v is not None}
            cursor = data.get("next_cursor")
            if isinstance(cursor, int) and not isinstance(cursor, bool):
                data["next_cursor"] = str(cursor)
            return data or {"ok": True}
        return {"ok": True} if result in (None, "") else {"result": result}
    if receipt.get("state") not in ("failed", "unknown"):
        return receipt
    unknown = receipt["state"] == "unknown"
    fields = result if isinstance(result, dict) else {}
    raw = fields.get("error") if isinstance(fields.get("error"), str) else ""
    coded = bool(raw) and len(raw) <= 64 and set(raw) <= CODE
    error = raw if coded else "effect_unknown" if unknown else "tool_failed"
    message = fields.get("message") if isinstance(fields.get("message"), str) else None
    if message is None:
        message = raw if raw and not coded else (
            "结果未知，可能已经生效；不要重复执行，先核对。" if unknown else "工具执行失败")
    out = {"ok": False, "error": error, "message": message}
    if unknown:
        out["status"] = "unknown"
    if fields.get("invalid_call") is True:
        out["executed"] = False
    for key, value in fields.items():
        if value is not None and key not in ("error", "message", "executed", "dispatched", "invalid_call") and key not in out:
            out[key] = value
    return out
