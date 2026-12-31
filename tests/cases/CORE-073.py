"""Client rev21 over the real owner HTTP service. No installer or live native agent is launched."""
from contextlib import contextmanager
import hashlib
import json
import os
import socketserver
import tempfile
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.harness.compact import Owner, call, reply
from tests.harness.person_nodes import run as person_nodes
from tests.peers.chat.recorder import Recorder
from tests.peers.personal.snowluma import verify as verify_qq_display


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
        with manager_peer() as (address, manager), o.svc.running(
                environment=dict(os.environ, YUKI_ENV_MANAGER_SOCKET=address, SNOWLUMA_VNC_HOST="")):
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

            agent_routes(ctx, o, http, token, connector, visitor["token"], other)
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
            computer_routes(ctx, o, http, token, visitor["token"], manager)
            http(base + "sync", token, catalog)
            server = select("server")
            o.op("person", "set-admin", o.actor, "false")
            http("/client/v1/computer", token, want=403)
            http("/client/v1/computer/files", token, want=403)
            http("/client/v1/computer/display-tickets", token, {}, 403)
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
        verify_qq_display(ctx, o, http, token, visitor["token"])
    person_nodes(ctx)
    return {"client_revision": meta["api_revision"], "connector_revision": meta["connector_protocol"]}


def agent_routes(ctx, o, http, token, connector, visitor, other):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from tests.peers.personal.wire4 import Daemon

    base = "/agents/v1/"
    route = base + "devices"
    host, port = o.svc.address.rsplit(":", 1)
    address = (host, int(port))
    device = connector["device_id"]
    http(route, connector["token"], want=401)
    http(route + "/" + device, visitor, want=404)
    http(base+"terminals?device_id="+device, visitor, want=404)
    http("/client/v1/computer", connector["token"], want=401)
    ctx.equal("unconnected device remains discoverable", http(route, token)["devices"],
              [{"id": device, "label": "Client21 fixture", "online": False}])
    ctx.equal("unrelated devices are not disclosed", http(route, visitor)["devices"], [])
    for collection in ("operations", "terminals"):
        ctx.equal("empty authenticated " + collection, http(base + collection, token),
                  {"items": [], "next_cursor": None})
        http(base + collection + "?limit=0", token, want=422)
        http(base + collection + "/" + key(), token, want=404)
    run = base + "terminals/" + key()
    http(run + "/control", token, dict(action="start", request_id=key()), 422)
    http(run + "/control", token, dict(action="cancel", request_id=key()), 404)
    http(run + "/controls/" + key(), token, want=404)
    with closing(Daemon(address, token)) as denied:
        ctx.equal("chat credential cannot open connector", denied.status, 401)
    entry = dict(id="fixture-1", label="Fixture", driver="test", capabilities=["list"])
    hello = dict(type="hello", protocol_version=5, device_id=device, instances=[entry])
    with closing(Daemon(address, connector["token"])) as peer:
        ctx.equal("paired connector opens authenticated wire", peer.status, 101)
        peer.send(hello)
        peer.send({"type": "ping"})
        ctx.equal("connector heartbeat after committed hello", peer.receive(), {"type": "pong"})
        directory = http(route, token)
        instance, = directory["instances"]
        public_id = instance["id"]
        ctx.equal("wire 5 directory owns the local instance",
                  [directory["connector_protocol"], instance["local_id"], instance["device_id"], instance["online"]],
                  [5, "fixture-1", device, True])
        sessions = base + "instances/" + public_id + "/sessions"
        http(sessions, visitor, want=404)
        with ThreadPoolExecutor(max_workers=1) as pool:
            for url, action, payload in [
                (route + "/" + device, "status", {"platform": "fixture", "full_access": False}),
                (sessions, "list", {"sessions": [{"id": "private-native-id", "title": "sample"}]}),
            ]:
                future = pool.submit(http, url, token)
                command = peer.receive()
                ctx.equal("connector received " + action, command["action"], action)
                peer.send(dict(type="response", id=command["id"], result=payload))
                result = future.result(timeout=8)
                if action == "list":
                    ctx.check("session identity is mapped at Host", result["sessions"][0]["title"] == "sample"
                              and "private-native-id" not in json.dumps(result))
                else:
                    ctx.equal("status is scoped to the connected device", result, dict(payload, device_id=device))
        sharing = "/client/v1/agent-shares"
        ctx.equal("sharing uses authenticated directory", http(sharing, token)["instances"][0]["instance_id"], public_id)
        body = dict(instance_id=public_id, grantee_person_id=other, label="controlled", request_id=key())
        grant = http(sharing, token, body)
        ctx.equal("shared grant replay", http(sharing, token, body), grant)
        ctx.equal("recipient sees the original grant", http(sharing, visitor)["received"][0]["id"], grant["id"])
        resource = sharing + "/" + grant["id"]
        stop = {"request_id": key()}
        ctx.equal("stop empty share", http(resource + "/stop", token, stop),
                  {"grant_id": grant["id"], "stopped": []})
        ctx.equal("revoke empty share", http(resource + "/revoke", token, {"request_id": key()})["state"], "revoked")
        with closing(Daemon(address, connector["token"])) as replacement:
            replacement.send(hello)
            replacement.send({"type": "catalog", "instances": []})
            ctx.equal("replacement catalog committed", replacement.receive(), {"type": "catalog_ack"})
            ctx.equal("empty catalog removes instance", http(route, token)["instances"], [])
            http(sessions, token, want=404)
            replacement.send({"type": "catalog", "instances": [entry]})
            ctx.equal("re-add catalog committed", replacement.receive(), {"type": "catalog_ack"})
            ctx.equal("same connector instance preserves ID", http(route, token)["instances"][0]["id"], public_id)


def computer_routes(ctx, o, http, token, visitor, manager):
    root = "/client/v1/computer"
    http(root, visitor, want=403)
    before=list(manager)
    for name in ("wake","sleep","snapshots","restore","control","display-tickets","snowluma/display-tickets"):
        http(root + "/" + name, visitor, {"request_id":key()}, 403)
    for name in ("files","files/content?path=fixture"):
        http(root + "/" + name, visitor, want=403)
    ctx.equal("no Manager calls from a nonadministrator",manager,before)
    ctx.equal("Manager readiness", http(root, token)["environment"], "running")
    http(root + "/control", token, dict(request_id=key(), action="return"), 422)
    http(root + "/restore", token, dict(request_id=key(), snapshot_id="invalid"), 422)
    http(root + "/files?cursor=malformed", token, want=422)
    ctx.equal("file list from Manager", http(root + "/files", token)["items"], [])
    with urlopen(Request("http://" + o.svc.address + root + "/files/content?path=fixture",
                         headers={"Authorization": "Bearer " + token}), timeout=8) as response:
        ctx.equal("Manager content bytes", response.read(), b"fixture")
    ticket = http(root + "/display-tickets", token, {})
    ctx.equal("ticket names display endpoint", ticket["ws_path"], root + "/display")
    display_stream(ctx, o.svc.address, ticket)
    http(root + "/snowluma/display-tickets", token, {}, 404)
    for suffix, method, args in [
        ("wake", "display_wake", {}),
        ("control", "control_set", {"action": "take"}),
        ("snapshots", "environment_snapshot", {"note": "fixture"}),
        ("sleep", "display_sleep", {"confirm_active_work_tabs": True}),
        ("restore", "environment_restore", {"snapshot_id": key(), "confirm_active_work": True}),
    ]:
        body = dict(request_id=key(), **args)
        result = http(root + "/" + suffix, token, body)
        ctx.equal("same Manager request replay " + suffix, http(root + "/" + suffix, token, body), result)
        ctx.equal("one original effect " + suffix, manager.count(method), 1)
        receipt = http("/client/v1/requests/" + body["request_id"], token)
        ctx.equal("original Manager receipt " + suffix, receipt["result"], result)
        http(root + "/wake" if suffix != "wake" else root + "/sleep", token, {"request_id": body["request_id"]}, 409)


@contextmanager
def manager_peer():
    """Bounded wire fixture. Requests cannot reach a configured system Manager."""
    calls = []

    class Peer(socketserver.StreamRequestHandler):
        def handle(self):
            frame = json.loads(self.rfile.readline(262145))
            method = frame["method"]
            calls.append(method)
            if method == "display_stream":
                self.connection.settimeout(6)
                version = b"RFB 003.008\n"
                self.wfile.write(b"{}\n" + version)
                # Passive viewers may refresh but cannot send a key without the lease.
                if self.rfile.read(24) == version + b"\x01\x01\x03" + bytes(9):
                    self.wfile.write(b"refreshed")
                return
            data = b"fixture" if method == "files_read" else b""
            response = {
                "environment_status": {"ready": True, "active_runs": [], "snapshots": []},
                "control_get": {"control": {"holder": "none"}, "help_requests": []},
                "tabs_list": {"tabs": []},
                "display_status": {"display": "available"},
                "control_request_get": {"error": "unknown_request"},
                "files_list": {"items": [], "next_after": None},
                "files_read": {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "name": "fixture"},
                "control_set": {"control": {"holder": "human"}},
                "display_wake": {"ready": True}, "display_sleep": {"ready": False},
                "environment_snapshot": {"snapshot": {"id": key(), "state": "ready"}},
                "environment_restore": {"restore": {"snapshot_id": frame["args"].get("snapshot_id"), "state": "done"}},
            }[method]
            self.wfile.write(json.dumps(response).encode() + b"\n" + data)

    with tempfile.TemporaryDirectory(prefix="manager-") as folder:
        path = os.path.join(folder, "peer.sock")
        with socketserver.ThreadingUnixStreamServer(path, Peer) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield path, calls
            finally:
                server.shutdown()
                thread.join()


def display_stream(ctx, address, ticket):
    from base64 import b64encode
    import socket
    from tests.peers.onebot.peer import Peer

    host, port = address.rsplit(":", 1)
    for expected in (101, 403):
        with socket.create_connection((host, int(port)), timeout=8) as conn, conn.makefile("rb") as stream:
            nonce = b64encode(os.urandom(16)).decode()
            conn.sendall((f'GET {ticket["ws_path"]}?ticket={ticket["ticket"]} HTTP/1.1\r\nHost: {address}\r\n'
                          'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                          f'Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Protocol: binary\r\n\r\n').encode())
            ctx.equal("display ticket is single-use", int(stream.readline().split()[1]), expected)
            if expected != 101:
                continue
            while stream.readline() not in (b"", b"\r\n"):
                pass
            peer = Peer.__new__(Peer)
            peer.socket = conn

            def binary(size):
                data = b""
                while len(data) < size:
                    header = stream.read(2)
                    if len(header) != 2 or header[0] != 130 or not 0 < header[1] < 126:
                        raise AssertionError("missing display binary response")
                    data += stream.read(header[1])
                return data

            version = b"RFB 003.008\n"
            ctx.equal("display version from isolated Manager", binary(12), version)
            peer.frame(2, version[:5])
            peer.frame(2, version[5:] + b"\x01\x01\x04\x01" + bytes(6) + b"\x03" + bytes(9))
            ctx.equal("refresh survived while unauthorized key was filtered", binary(9), b"refreshed")
