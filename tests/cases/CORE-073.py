"""Client rev21 over the real owner HTTP service. No installer or live native agent is launched."""
import json
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder


def key():
    return str(uuid.uuid4())


def run(ctx):
    o = Owner(ctx, "client21", 72)

    def http(path, token=None, body=None, want=200, method=None, session=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if session:
            headers["X-Yuki-Conversation"] = session
        request = Request("http://" + o.svc.address + path,
                          data=None if body is None else json.dumps(body).encode(),
                          headers=headers, method=method)
        try:
            with urlopen(request, timeout=8) as response:
                status, data = response.status, json.load(response)
        except HTTPError as error:
            status, data = error.code, {}
        ctx.equal(request.get_method() + " " + path, status, want)
        return data.get("data", data)

    def pair(person, purpose="chat"):
        code = o.op("personal", "issue", person, key(), purpose)["code"]
        return http("/client/v1/pair" if purpose == "chat" else "/agents/v1/pair",
                    body={"code": code, "device_label": "Client21 fixture"})

    with Recorder() as model:
        o.config(model, binding=False)
        with o.svc.running():
            meta = http("/client/v1/meta")
            ctx.equal("client and connector versions", (meta["api_revision"], meta["connector_protocol"]), (21, 5))
            ctx.check("public identity", bool(meta["character"]["id"]))
            other = key()
            o.op("person", "create", other)
            a, b, visitor = pair(o.actor), pair(o.actor), pair(other)
            connector = pair(o.actor, "connector")
            token = a["token"]
            me = http("/client/v1/me", token)
            http("/client/v1/me", connector["token"], want=401)
            sessions = "/client/v1/acp/sessions"
            create = {"request_id": key()}
            session = http(sessions, token, create)["session_id"]
            ctx.equal("same operation keeps the session", http(sessions, token, create)["session_id"], session)
            ctx.equal("different operation creates another session",
                      http(sessions, token, {"request_id": key()})["session_id"] == session, False)
            ctx.equal("ACP request scope", http("/client/v1/me", token, session=session)["request_scope"], session)
            http(sessions + "/" + session, visitor["token"], want=404)
            http("/client/v1/me", visitor["token"], want=404, session=session)
            ctx.equal("recovered operation", http("/client/v1/requests/" + create["request_id"], token)["operation_kind"],
                      "client.acp_session_new")
            ctx.write("client-rev21-domain-contract.json", meta)

            grants = "/client/v1/computer-access"
            body = {"request_id": key(), "device_id": connector["device_id"],
                    "grantee_person_id": other, "label": "inbox", "access": "receive_files"}
            http(grants, token, dict(body, access="full"), 422)
            http(grants, token, dict(body, device_id=a["device_id"]), 404)
            http(grants, visitor["token"], body, 404)
            grant = http(grants, token, body)
            ctx.equal("same grant", http(grants, token, body), grant)
            http(grants, token, dict(body, label="changed"), 409)
            got = http(grants, visitor["token"])["received"][0]
            ctx.check("receiver never sees connector identity", connector["device_id"] not in json.dumps(got))
            end = grants + "/" + grant["id"] + "/revoke"
            http(end, visitor["token"], {"request_id": key()}, 404)
            ctx.equal("owner revokes", http(end, token, {"request_id": key()})["state"], "revoked")
            http(grants, token, dict(body, request_id=key()))
            o.op("personal", "revoke", connector["device_id"])
            states = sorted(item["state"] for item in http(grants, visitor["token"])["received"])
            ctx.equal("revocation is checked on every read", states, ["device_revoked", "revoked"])
            ctx.write("computer-access.json", {"states": states})

            base = "/client/v1/updates/"
            device = dict(id="desktop", scope="device", label="Desktop", current="1",
                          available="2", detail="fixture", reference="release-2")
            deployment = dict(device, id="server", scope="deployment")
            catalog = {"targets": [device, deployment]}

            def inventory():
                return {row["id"]: row["token"] for row in o.op("personal", "update-inventory", o.actor)["targets"]}

            def select(item, ttl=600):
                op = o.op("personal", "approve-update", o.actor, key(), inventory()[item], "--ttl", ttl)
                return {"operation_id": op["operation_id"]}

            http(base + "sync", token, catalog, 403, session=session)
            http(base + "sync", token, {"targets": [device, device]}, 422)
            ctx.equal("no implicit selection", http(base + "sync", token, catalog), {"pending": []})
            ctx.equal("member cannot offer server updates", sorted(inventory()), ["desktop"])
            selected = select("desktop")
            for wrong in (b, visitor):
                ctx.equal("claim restricted to installer", http(base + "claim", wrong["token"], selected), {"claimed": False})
            completed = dict(selected, status="succeeded", detail="verified")
            ctx.equal("result requires claim", http(base + "result", token, completed), {"recorded": False})
            for claimed in (True, False):
                ctx.equal("claim exactly once", http(base + "claim", token, selected), {"claimed": claimed})
            ctx.equal("running selection survives offer withdrawal",
                      http(base + "sync", token, {"targets": []})["pending"],
                      [dict(selected, target=device, status="running")])
            ctx.equal("wrong device receipt", http(base + "result", b["token"], completed), {"recorded": False})
            for receipt in (dict(completed, status="unknown"), completed, completed):
                ctx.equal("installer receipt", http(base + "result", token, receipt), {"recorded": True})
            ctx.equal("terminal receipt cannot change", http(base + "result", token, dict(completed, status="failed")),
                      {"recorded": False})
            o.op("person", "set-admin", o.actor, "true")
            http(base + "sync", token, catalog)
            server = select("server")
            o.op("person", "set-admin", o.actor, "false")
            ctx.equal("former administrator cannot claim", http(base + "claim", token, server), {"claimed": False})
            expired = select("desktop", 1)
            time.sleep(1.1)
            ctx.equal("expired claim denied", http(base + "claim", token, expired), {"claimed": False})
            withdrawn = select("desktop")
            http(base + "sync", token, {"targets": [dict(device, reference="release-3")]})
            ctx.equal("changed reference requires new approval", http(base + "claim", token, withdrawn), {"claimed": False})
            ctx.write("installation-claims.json", o.rows("SELECT status,detail FROM installation_operations ORDER BY rowid"))

            devices = "/client/v1/devices/"
            path = devices + b["device_id"]
            delete = {"request_id": key()}
            http(path + "/delete", token, delete, 409)
            http(devices + connector["device_id"] + "/delete", token, delete, 409)
            http(path, token, method="DELETE")
            http("/client/v1/me", b["token"], want=401)
            http(path + "/delete", visitor["token"], delete, 404)
            for replay in (False, True):
                ctx.equal("deletion replay", http(path + "/delete", token, delete)["replay"], replay)
            ctx.check("deleted device is invisible", b["device_id"] not in json.dumps(http("/client/v1/me", token)))
            ctx.equal("revocation receipt stays readable",
                      http("/client/v1/requests/" + delete["request_id"], token)["result"]["deleted"], True)
            ctx.write("device-delete-history.json", {"deleted": o.rows("SELECT count(*) FROM deleted_chat_devices")[0][0]})

            o.human("accept this original QQ Work")
            _, q = o.wire(model)
            reply(q, calls=[call("accept", "manage_task", {"action": "start", "goal": "private handoff"})])
            turn, q = o.wire(model)
            try:
                result = json.loads(next(m["content"] for m in turn["messages"] if m.get("tool_call_id") == "accept"))
                work = "/client/v1/works/" + result["work_id"]
                source = http(work, token)["source"]
                move = {"request_id": key(), "conversation_id": me["conversation_id"], "previous_id": None}
                http(work + "/move", visitor["token"], move, 404)
                foreign = http("/client/v1/me", visitor["token"])["conversation_id"]
                http(work + "/move", token, dict(move, conversation_id=foreign), 404)
                moved = http(work + "/move", token, move)
                ctx.check("move replay", http(work + "/move", token, move)["replay"])
                http(work + "/move", token, dict(move, request_id=key()), 409)
                view = http(work, token)
                ctx.equal("original source retained", view["source"], source)
                ctx.equal("moved destination", view["result_delivery"]["conversation_id"], me["conversation_id"])
                ctx.equal("move version", view["move"]["id"], moved["id"])
                reply(q, calls=[call("moved-send", "send", {"text": "first moved result"})])
                _, q = o.wire(model)
                delivery = http(work, token)["results"][-1]
                ctx.equal("unaddressed send delivered in App", (delivery["conversation_id"], delivery["text"]),
                          (me["conversation_id"], "first moved result"))
                next_move = http(work + "/move", token, {"request_id": key(), "previous_id": moved["id"],
                                                         "conversation_id": session})
                reply(q, calls=[call("next-send", "send", {"text": "second moved result"})])
                _, q = o.wire(model)
                results = http(work, token)["results"]
                ctx.equal("each send keeps its original accepted destination",
                          [row["conversation_id"] for row in results], [me["conversation_id"], session])
                ctx.equal("moving leaves original input intact", http(work, token)["source"], source)
                ctx.write("move-grant-authority.json", {"original": source, "move": moved,
                                                        "next_move": next_move, "results": results})
            finally:
                reply(q, "acknowledged")
        with o.svc.running():
            http("/client/v1/me", b["token"], want=401)
            ctx.equal("revocations survive restart",
                      sorted(item["state"] for item in http(grants, visitor["token"])["received"]), states)
    return {"client_revision": meta["api_revision"], "connector_revision": meta["connector_protocol"]}
