"""Account-free Xiaomi Share sessions using the public 'Everyone' mode only."""
from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import struct
import sys
import time
from contextlib import asynccontextmanager
from functools import lru_cache

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .lan import link
from .wire import Event, Fields, ShareError, event, message, protect, read_protected, require

SERVICE = "com.miui.mishare.connectivity:miLyraShareTransfer"
APPLICATION = "org.cliphist.windows"
PUBLIC = 48
# Fixed public-mode protocol parameters, not a password or a private credential.
_SALT = bytes.fromhex("5ed5a3f836f6b54f7b1efad02714d5177b8a1f0f19e369cc0be8d98ba6297317")
_PC_CAPABILITIES = bytes.fromhex("0100ffff0000001500030000000000040000ff00000600010000000101")


def _ms():
    return time.time_ns() // 1_000_000


@lru_cache(maxsize=1)
def _identity():
    source = sys.executable if getattr(sys, "frozen", False) else __file__
    digest = hashlib.sha256()
    with open(source, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    fingerprint = digest.digest().hex(":").upper()
    return {1: 2, 2: APPLICATION, 3: fingerprint, 5: _PC_CAPABILITIES}


def _wrap(kind: int, body: bytes):
    require(len(body) <= 65531)
    return struct.pack(">BBH", kind, 4, len(body) + 4) + body


def _tunnel(kind, payload):
    return struct.pack(">BxBBH10x", 16, kind, 16, len(payload) + 16) + payload


def _payload(data, kind):
    require(len(data) >= 16 and struct.unpack_from(">BxBBH", data) == (16, kind, 16, len(data)))
    return data[16:]


class Session:
    """One short-lived encrypted channel with no saved device identity."""
    def __init__(self, control, name):
        self.control = control
        self.device = {2: secrets.token_hex(4).upper(), 5: 21, 6: name}
        self.dest = 0
        self.number = 0
        self.key = None
        self._cipher = None
        self.messages = asyncio.Queue(maxsize=96)
        self.inline = None
        self.peer_name = "小米设备"

    def physical(self, kind, data):
        packet = {1: 0 if kind == 5 else 0x170001, 2: kind, kind + 2: data}
        self.control.send(_wrap(9, message({2: {2: packet}})))

    async def pump(self):
        # Reply to phone heartbeats even during a confirmation prompt or disk I/O.
        try:
            while True:
                packet = await self.control.read()
                require(len(packet) >= 4 and packet[1] == 4 and int.from_bytes(packet[2:4], "big") == len(packet))
                body = packet[4:]
                if packet[0] == 9:
                    physical = Fields(body).child(2).child(2)
                    if 6 in physical.values:
                        ping = physical.child(6)
                        self.physical(5, {1: _ms(), 2: ping.num(2, 0), 3: ping.num(1, 0), 4: 0})
                        continue
                    if 8 in physical.values:
                        raise ShareError("对方已断开连接")
                await self.messages.put((packet[0], body))
        except Exception as exc:
            await self.messages.put(exc)

    async def next(self, kind):
        packet = await self.messages.get()
        if isinstance(packet, Exception):
            raise packet
        require(packet[0] == kind, "手机选择了不支持的互传方式，请检查可见范围")
        return packet[1]

    def logical(self, kind, data):
        payload = message({1: kind, kind + 1: data})
        if self._cipher is not None:
            payload = protect(self._cipher, payload)
        frame = {1: 1, 2: self.dest, 3: self.number, 4: int(self._cipher is not None), 5: payload}
        self.control.send(_wrap(17, message({2: {1: frame}})))

    async def expect(self, kind):
        frame = Fields(await self.next(17)).child(2).child(1)
        self.number = self.number or frame.num(3)
        require(0 < self.number == frame.num(3) < 2**32)
        self.dest = frame.num(1)
        require(frame.num(4, 0) == int(self._cipher is not None))
        body = frame.raw(5)
        plain = Fields(read_protected(self._cipher, body) if self._cipher is not None else body)
        require(plain.num(1) == kind, "对方结束了连接或不支持所有人可见")
        return plain.child(kind + 1)

    async def exchange(self, initiator):
        private = ec.generate_private_key(ec.SECP256R1())
        point = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        nonce = os.urandom(32)
        proposal = {1: 1, 2: nonce, 3: 32, 4: 2, 5: {1: 1, 2: point}}
        role = 1 if initiator else 2
        packet = {1: 1, 2: {1: 5, 2: 6, 8: {1: role, role + 1: {1: proposal}}}}
        if initiator:
            self.logical(6, packet)
        incoming = await self.expect(6)
        auth = incoming.child(2)
        require(auth.num(1) == 5 and auth.num(2) == 6)
        answer = auth.child(8)
        require(answer.num(1) == 3 - role)
        suite = answer.child(4 - role).child(1)
        require((suite.num(1), suite.num(3), suite.num(4)) == (1, 32, 2))
        challenge, params = suite.raw(2), suite.child(5)
        peer_point = params.raw(2)
        require(len(challenge) == 32 and params.num(1) == 1 and len(peer_point) == 65 and peer_point[0] == 4)
        remote = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_point)
        info = nonce + challenge if initiator else challenge + nonce
        secret = private.exchange(ec.ECDH(), remote)
        if not initiator:
            self.logical(6, packet)
        self.key = HKDF(hashes.SHA256(), 32, _SALT, info).derive(secret)
        self._cipher = AESGCM(self.key)

    async def handshake(self, outgoing, medium=128):
        if outgoing:
            self.number = 0x170002
            self.physical(1, {1: _ms(), 2: self.device, 3: medium, 5: 128})
        greeting = Fields(await self.next(9)).child(2).child(2)
        require(greeting.num(2) == (2 if outgoing else 1))
        details = greeting.child(4 if outgoing else 3)
        name = Fields(details.raw(2, b"")).raw(6, b"").decode(errors="replace")
        self.peer_name = "".join(c for c in name if c.isprintable())[:48] or "小米设备"
        sync = {1: 10000, 2: PUBLIC, 5: b""}
        if outgoing:
            self.logical(5, {**sync, 4: SERVICE})
        else:
            medium = details.num(3)
            require(medium in (128, 256))
            self.physical(2, {1: _ms(), 2: self.device, 3: medium})
        remote = await self.expect(5)
        require(remote.num(2, PUBLIC if outgoing else 0) == PUBLIC, "请将手机的小米互传设为所有人可见")
        if not outgoing:
            service = remote.raw(4)
            require(service.endswith(b":miLyraShareTransfer") and len(service) <= 160)
            self.logical(5, sync)
        await self.exchange(outgoing)
        if outgoing:
            identity = await asyncio.to_thread(_identity)
            self.logical(1, {1: 1, 2: SERVICE, 3: identity, 4: PUBLIC, 5: 10000, 6: 128})
            require((await self.expect(2)).num(1, 0) == 0, "手机未接受连接，请检查小米互传可见范围")
            self.logical(3, {1: 0})
        else:
            request = await self.expect(1)
            require(request.raw(2) == service and request.num(4) == PUBLIC)
            self.inline = Fields(request.raw(3, b"")).raw(10, b"")
            self.logical(2, {1: 0, 2: {1: 2, 2: APPLICATION, 6: 1}, 3: 1})
            require((await self.expect(3)).num(1, 0) == 0)

    def tunnel(self, kind, data, *, lane=False):
        require(0 < self.dest < 2**32)
        header = bytes([self.dest & 255, 1]) if lane else bytes([self.dest & 255])
        body = protect(self._cipher or self.key, _tunnel(kind, data))
        self.control.send(_wrap(41 if lane else 33, header + body))

    async def proxy(self, kind):
        body = await self.next(33)
        require(len(body) > 1)
        return _payload(read_protected(self._cipher or self.key, body[1:]), kind)


@asynccontextmanager
async def session(control, name, *, outgoing, medium=128):
    s = Session(control, name)
    worker = asyncio.create_task(s.pump())
    try:
        await asyncio.wait_for(s.handshake(outgoing, medium), 20 if outgoing else 8)
        yield s
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


class Proxy:
    """Outgoing control events are multiplexed over the original session."""
    def __init__(self, s, channel):
        self.s = s
        self.channel = channel

    @classmethod
    async def connect(cls, s):
        s.tunnel(5, message({1: 1, 2: s.number, 3: 128}))
        reply = Fields(await s.proxy(6))
        require(reply.num(3, 0) == 0 and 0 < reply.num(2) < 2**32)
        return cls(s, reply.num(2))

    def post(self, kind, fields):
        payload = event(kind, fields)
        self.s.tunnel(1, struct.pack(">IHHI", self.channel, 0x8238, len(payload) + 8, 1) + payload)

    async def read(self, kind):
        body = await self.s.proxy(1)
        require(len(body) >= 12 and body[4] == 0x82)
        require(struct.unpack_from(">HI", body, 6) == (len(body) - 4, 1))
        return Event(body[12:], kind)


class Inbox:
    """Phones negotiate an additional short-lived UDP channel for inbound events."""
    def __init__(self, pipe, key):
        self.pipe = pipe
        self.key = key
        self._cipher = AESGCM(key)
        self.serial = 0

    def post(self, kind, fields):
        packet = event(kind, {0: self.serial, **fields})
        self.serial += 1
        body = protect(self._cipher, event(1, {0: packet}))
        self.pipe.send(struct.pack(">HHI", 0x8258, len(body) + 8, 1) + body)

    async def read(self, kind):
        packet = await self.pipe.read()
        require(len(packet) >= 8 and packet[1] & 15 == 8)
        require(struct.unpack_from(">HI", packet, 2) == (len(packet), 1))
        frame = Event(read_protected(self._cipher, packet[8:]), 1)
        return Event(frame.raw(0), kind)


@asynccontextmanager
async def receive_channel(s, net):
    raw = await asyncio.wait_for(s.next(41), 12)
    require(len(raw) >= 3 and raw[0] and raw[1] in (0, 1))
    data = read_protected(s._cipher or s.key, raw[2:]) if raw[1] else raw[2:]
    setup = Fields(_payload(data, 2))
    request, key = setup.num(1), setup.raw(4)
    require(setup.num(2, 1) == 1 and len(key) == 32)
    # A separate connection number must be bound by the earlier encrypted request.
    if setup.num(3) != s.number:
        announced = Fields(s.inline)
        require(all(setup.values.get(k) == announced.values.get(k) for k in (1, 3, 4)))
        require(announced.num(2, 1) == 1)
    token = secrets.randbelow(2**30 - 1) + 1
    async with link(net, only=s.control.remote[0]) as pipe:
        s.tunnel(3, message({1: request, 2: token, 3: pipe.port, 5: 1}), lane=True)
        hello = Event(await asyncio.wait_for(pipe.read(), 12), 0)
        require(hello.num(0) == token)
        pipe.send(event(4, {0: token, 1: 0xff00}))
        yield Inbox(pipe, key)
        await pipe.drain()
