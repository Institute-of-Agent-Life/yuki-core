"""What a tool result tells the model under contract 41: business data on success, or
{ok: false, error, message}, with status "unknown" when the effect may have happened."""
import json
from pathlib import Path

CONTRACT = Path(__file__).resolve().parents[2] / "src/tools/contract-41.json"


def state(payload):
    """The receipt state a model-visible tool result stands for."""
    if isinstance(payload, dict) and payload.get("ok") is False:
        return "unknown" if payload.get("status") == "unknown" else "failed"
    return "confirmed"


def receipt(payload):
    """A case written against receipts reads a contract-41 result through this view: the state the
    result stands for, and the result itself."""
    return {"state": state(payload), "result": payload}


def declaration(name):
    """The wire function contract 41 pins for one built-in tool."""
    tool = next(t for t in json.loads(CONTRACT.read_text(encoding="utf-8"))["tools"] if t["name"] == name)
    return {"name": tool["name"], "description": tool["description"], "parameters": tool["parameters"]}


def data(value):
    """A backend result as the model sees it: null fields are left out."""
    return {k: v for k, v in value.items() if v is not None}


def send_args(args):
    """An old send call's arguments as contract 41 spells them: the file in file{}, as_file for a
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
