"""Small RFC 6455 universal reverse peer used only by the offline test suite."""

import base64
import hashlib
import json
import os
import select
import socket
import struct
import time


class Peer:
    # The core asks who is in a group whenever a second Bot comes or goes. A test that is not about that never sees
    # the question: this Bot says it is in no such group, which moves nothing.
    routes = False
    # It also reads a quoted message it never heard. A test that is not about that has none to give.
    quotes = False

    def __init__(self, address, bot, key, *, claimed=None, path=None):
        host, port = address.rsplit(":", 1)
        self.socket = socket.create_connection((host, int(port)), timeout=5)
        nonce = base64.b64encode(os.urandom(16)).decode()
        headers = [
            f"GET {path or '/onebot/' + bot} HTTP/1.1",
            f"Host: {address}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Version: 13",
            "Sec-WebSocket-Key: " + nonce,
            "X-Client-Role: Universal",
            "X-Self-ID: " + (claimed or bot),
            *(["Authorization: Bearer " + key] if key is not None else []),
            "",
            "",
        ]
        self.socket.sendall("\r\n".join(headers).encode())
        # Unbuffered, so what has arrived is either read or still on the socket for a select to see.
        self.reader = self.socket.makefile("rb", buffering=0)
        self.held = []
        status = self.reader.readline().decode()
        received = {}
        while (line := self.reader.readline()) not in (b"", b"\r\n"):
            name, value = line.decode().strip().split(":", 1)
            received[name.lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1(
                (nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()
        ).decode()
        if " 101 " not in status or received.get("sec-websocket-accept") != expected:
            self.close()
            raise ValueError("websocket handshake rejected: " + status.strip())

    def close(self):
        self.reader.close()
        self.socket.close()

    def frame(self, opcode, data):
        n = len(data)
        length = (
            bytes([128 + n])
            if n < 126
            else b"\xfe" + struct.pack("!H", n)
            if n < 65536
            else b"\xff" + struct.pack("!Q", n)
        )
        mask = os.urandom(4)
        self.socket.sendall(
            bytes([128 + opcode])
            + length
            + mask
            + bytes(x ^ mask[i % 4] for i, x in enumerate(data))
        )

    def send(self, body):
        raw = json.dumps(body).encode()
        self.frame(1, raw)
        return raw

    def exactly(self, count):
        data = b""
        while len(data) < count and (piece := self.reader.read(count - len(data))):
            data += piece
        return data

    def message(self):
        """The next frame from the core, or None once it closes; a ping is answered and is False."""
        start = self.exactly(2)
        if len(start) != 2:
            return None
        opcode = start[0] & 15
        n = start[1] & 127
        if n == 126:
            n = struct.unpack("!H", self.exactly(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self.exactly(8))[0]
        if n > 1048576:
            raise ValueError("oversized test frame")
        data = self.exactly(n)
        if opcode == 8:
            self.closure = (struct.unpack("!H", data[:2])[0], data[2:].decode()) if len(data) >= 2 else None
            return None
        if opcode == 9:
            self.frame(10, data)
        return json.loads(data) if opcode == 1 else False

    def routing(self, frame):
        """Whether this was a question about who answers a group or what a message quotes, which is answered here."""
        echo = str(frame.get("echo")) if isinstance(frame, dict) else ""
        if echo.startswith("route-") and not self.routes:
            message = "not a member"
        elif echo.startswith("quote-") and not self.quotes:
            message = "no such message"
        else:
            return False
        try:
            self.send({"echo": echo, "status": "failed", "retcode": 100, "data": None, "message": message})
        except OSError:
            pass  # the core has closed this connection, which the next read says
        return True

    def receive(self):
        if getattr(self, "held", None):
            return self.held.pop(0)
        while True:
            frame = self.message()
            if frame is not False and not self.routing(frame):
                return frame

    def idle(self, seconds):
        """Nothing for the test arrives in this time. What does arrive is kept for the next receive."""
        deadline = time.monotonic() + seconds
        while not self.held and select.select([self.socket], [], [], max(0, deadline - time.monotonic()))[0]:
            frame = self.message()
            if frame is not False and not self.routing(frame):
                self.held.append(frame)
        return not self.held
