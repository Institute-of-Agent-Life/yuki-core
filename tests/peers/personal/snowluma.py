"""Disposable VNC peer for the actual QQ display HTTP and WebSocket endpoints."""
from base64 import b64encode
from contextlib import contextmanager
import os
import queue
import socket
import socketserver
import threading

from tests.peers.onebot.peer import Peer


VERSION = b"RFB 003.008\n"
PRESS = b"\x04\x01\0\0\0\0\0A"
REFRESH = b"\x03" + bytes(9)
RELEASE = b"\x04\0\0\0\0\0\0A"


@contextmanager
def gateway():
    results = queue.Queue()
    reject = threading.Event()

    class Display(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(8)
            self.wfile.write(VERSION)
            if self.rfile.read(12) != VERSION:
                raise ValueError("VNC version mismatch")
            # Include unsecured mode first to ensure the Host insists on type 2.
            self.wfile.write(b"\x02\x01\x02")
            if self.rfile.read(1) != b"\x02":
                raise ValueError("VNC authentication not selected")
            self.wfile.write(b"fixture-00000001")
            # Independent OpenSSL ECB vector for the disposable fixture1 VNC peer.
            if self.rfile.read(16) != bytes.fromhex("14675282fcb6e44cdedc3b25c1231fac"):
                raise ValueError("VNC response mismatch")
            if reject.is_set():
                self.wfile.write(b"\0\0\0\x01")
                results.put("rejected")
                return
            self.wfile.write(bytes(4))
            if self.rfile.read(1) != b"\x01":
                raise ValueError("display must be shared")
            first = self.rfile.read(1)
            if first == PRESS[:1]:
                if first + self.rfile.read(17) != PRESS + REFRESH:
                    raise ValueError("unexpected controller input")
                self.wfile.write(b"controller")
                results.put(self.rfile.read(len(RELEASE)) == RELEASE)
            elif first + self.rfile.read(9) == REFRESH:
                self.wfile.write(b"viewer")
                results.put(self.rfile.read(1) == b"")
            else:
                raise ValueError("unexpected viewer input")

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Display) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield dict(os.environ, YUKI_ENV_MANAGER_SOCKET="", SNOWLUMA_VNC_HOST="127.0.0.1", SNOWLUMA_VNC_PORT=str(server.server_address[1]),
                       SNOWLUMA_VNC_PASSWORD="fixture1"), results, reject
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def connect(ctx, address, ticket, expected=101):
    host, port = address.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=8) as conn, conn.makefile("rb") as stream:
        nonce = b64encode(os.urandom(16)).decode()
        conn.sendall((f'GET {ticket["ws_path"]}?ticket={ticket["ticket"]} HTTP/1.1\r\nHost: {address}\r\n'
                      'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                      f'Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Protocol: binary\r\n\r\n').encode())
        ctx.equal("QQ display redemption", int(stream.readline().split()[1]), expected)
        if expected != 101:
            yield None
            return
        while stream.readline() not in (b"", b"\r\n"):
            pass
        client = Peer.__new__(Peer)
        client.socket = conn

        def exchange(view):
            def receive(size):
                payload = b""
                while len(payload) < size:
                    header = stream.read(2)
                    if len(header) != 2 or header[0] != 130 or not 0 < header[1] < 126:
                        raise AssertionError("expected a short binary display frame")
                    data = stream.read(header[1])
                    if len(data) != header[1]:
                        raise AssertionError("truncated display frame")
                    payload += data
                return payload

            ctx.equal("QQ display protocol", receive(12), VERSION)
            client.frame(2, VERSION)
            ctx.equal("no VNC challenge reaches the client", receive(2), b"\x01\x01")
            client.frame(2, b"\x01")
            ctx.equal("QQ display connected", receive(4), bytes(4))
            client.frame(2, b"\x01" + PRESS[:3])
            client.frame(2, PRESS[3:] + REFRESH)
            ctx.equal("QQ display input permission", receive(len(view)), view)

        def disconnected():
            try:
                header = stream.read(2)
            except ConnectionResetError:
                return True
            return not header or header[0] == 136

        yield exchange, disconnected


def verify(ctx, owner, http, token, visitor):
    route = "/client/v1/computer/snowluma/display-tickets"
    control = route + "?control=true"
    with gateway() as (env, results, reject), owner.svc.running(environment=env):
        address = owner.svc.address
        owner.op("person", "set-admin", owner.actor, "true")
        http(route, visitor, {}, 403)
        http(route + "?control=invalid", token, {}, 422)
        ctx.check("QQ display configured", http("/client/v1/computer", token)["snowluma_display"])
        first = http(control, token, {})
        competing = http(control, token, {})
        pending = http(route, token, {})
        ctx.check("QQ display tickets are distinct", len({t["ticket"] for t in (first, competing, pending)}) == 3)
        with connect(ctx, address, first) as (exchange, closed):
            exchange(b"controller")
            http(control, token, {}, 409)
            for used in (first, competing):
                with connect(ctx, address, used, expected=403):
                    pass
            with connect(ctx, address, http(route, token, {})) as (view, ended):
                view(b"viewer")
                owner.op("person", "set-admin", owner.actor, "false")
                ctx.check("revoked QQ displays close", closed() and ended())
                ctx.check("input released on QQ revocation", all(results.get(timeout=8) for _ in range(2)))
        with connect(ctx, address, pending, expected=403):
            pass
        owner.op("person", "set-admin", owner.actor, "true")
        reject.set()
        with connect(ctx, address, http(control, token, {})) as (_, closed):
            ctx.equal("reacquired controller reaches configured VNC", results.get(timeout=8), "rejected")
            ctx.check("rejected VNC never reaches client", closed())
        owner.op("person", "set-admin", owner.actor, "false")
