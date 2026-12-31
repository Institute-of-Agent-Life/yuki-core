"""A certificate authority of a test's own, made anew each time so that no key is kept: P-256 and X.509 by hand, for
the harness has only Python's library. Nothing here is constant-time; it guards nothing."""

import base64
import hashlib
import secrets
import ssl
from pathlib import Path

P = 2**256 - 2**224 + 2**192 + 2**96 - 1
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def add(a, b):
    if a is None or b is None:
        return a or b
    if a[0] == b[0] and (a[1] + b[1]) % P == 0:
        return None
    slope = (3 * a[0] ** 2 - 3) * pow(2 * a[1], -1, P) if a == b else (b[1] - a[1]) * pow(b[0] - a[0], -1, P)
    x = (slope * slope - a[0] - b[0]) % P
    return x, (slope * (a[0] - x) - a[1]) % P


def times(k, point):
    total = None
    while k:
        if k & 1:
            total = add(total, point)
        point, k = add(point, point), k >> 1
    return total


def der(tag, *parts):
    body = b"".join(parts)
    size = len(body)
    length = bytes([size]) if size < 128 else bytes([0x80 | (size.bit_length() + 7) // 8]) + size.to_bytes(
        (size.bit_length() + 7) // 8, "big")
    return bytes([tag]) + length + body


def sequence(*parts):
    return der(0x30, *parts)


def integer(value):
    return der(2, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def oid(*arcs):
    out = bytes([arcs[0] * 40 + arcs[1]])
    for arc in arcs[2:]:
        groups = [arc & 127]
        while arc := arc >> 7:
            groups.insert(0, arc & 127 | 128)
        out += bytes(groups)
    return der(6, out)


SIGNED = sequence(oid(1, 2, 840, 10045, 4, 3, 2))
CURVE = oid(1, 2, 840, 10045, 3, 1, 7)


def pem(name, data):
    lines = base64.encodebytes(data).decode()
    return f"-----BEGIN {name}-----\n{lines}-----END {name}-----\n"


class Key:
    def __init__(self):
        self.secret = secrets.randbelow(N - 1) + 1
        self.public = b"\x04" + b"".join(part.to_bytes(32, "big") for part in times(self.secret, G))

    def sign(self, data):
        k = secrets.randbelow(N - 1) + 1
        r = times(k, G)[0] % N
        s = pow(k, -1, N) * (int.from_bytes(hashlib.sha256(data).digest(), "big") + r * self.secret) % N
        return sequence(integer(r), integer(s))

    def pem(self):
        return pem("EC PRIVATE KEY", sequence(integer(1), der(4, self.secret.to_bytes(32, "big")), der(0xa0, CURVE),
                                              der(0xa1, der(3, b"\0", self.public))))


def named(name):
    return sequence(der(0x31, sequence(oid(2, 5, 4, 3), der(12, name.encode()))))


def extension(arcs, value, critical=False):
    return sequence(oid(*arcs), der(1, b"\xff") if critical else b"", der(4, value))


def certificate(subject, key, issuer, signer, *extensions):
    body = sequence(der(0xa0, integer(2)), integer(secrets.randbits(64) | 1), SIGNED, named(issuer),
                    sequence(der(23, b"200101000000Z"), der(23, b"491231235959Z")), named(subject),
                    sequence(sequence(oid(1, 2, 840, 10045, 2, 1), CURVE), der(3, b"\0", key.public)),
                    der(0xa3, sequence(*extensions)))
    return pem("CERTIFICATE", sequence(body, SIGNED, der(3, b"\0", signer.sign(body))))


def trusted(folder, host):
    """The file that names the authority, and how a server of `host` speaks TLS."""
    folder = Path(folder)
    root, leaf = Key(), Key()
    authority, server = folder / "ca.pem", folder / "server.pem"
    authority.write_text(certificate("Yuki test CA", root, "Yuki test CA", root,
                                     extension((2, 5, 29, 19), sequence(der(1, b"\xff")), critical=True),
                                     extension((2, 5, 29, 15), der(3, b"\x02\x04"), critical=True)))
    server.touch(mode=0o600)
    server.write_text(leaf.pem() + certificate(
        host, leaf, "Yuki test CA", root, extension((2, 5, 29, 17), sequence(der(0x82, host.encode()))),
        extension((2, 5, 29, 37), sequence(oid(1, 3, 6, 1, 5, 5, 7, 3, 1)))))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(server)
    return authority, context
