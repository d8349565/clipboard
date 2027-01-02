"""Wire formats used by the public LAN service. No account credentials."""
from __future__ import annotations

import os
import struct

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class ShareError(Exception):
    """A presentable error. Never put remote text or local file contents here."""


def require(condition, reason="对方使用了不兼容的互传格式") -> None:
    if not condition:
        raise ShareError(reason)


def _uint(n: int) -> bytes:
    require(0 <= n < 2**64)
    buf = bytearray()
    while n >= 128:
        buf.append(128 | (n & 127))
        n >>= 7
    buf.append(n)
    return bytes(buf)


def message(fields: dict) -> bytes:
    """Only the unsigned and length-delimited protobuf wire types are sent."""
    out = bytearray()
    for tag, value in fields.items():
        for v in value if isinstance(value, list) else (value,):
            if v is None:
                continue
            if isinstance(v, int):
                out.extend(_uint(tag << 3) + _uint(v))
            else:
                if isinstance(v, str):
                    v = v.encode()
                if isinstance(v, dict):
                    v = message(v)
                out.extend(_uint(tag << 3 | 2) + _uint(len(v)))
                out.extend(v)
    return bytes(out)


class Fields:
    def __init__(self, data: bytes):
        self.values: dict[int, list] = {}
        pos = 0

        def integer():
            nonlocal pos
            n = 0
            for shift in range(0, 64, 7):
                require(pos < len(data))
                b = data[pos]
                pos += 1
                n |= (b & 127) << shift
                if b < 128:
                    require(n < 2**64)
                    return n
            raise ShareError("互传数据格式错误")

        count = 0
        while pos < len(data):
            tag, wire = divmod(integer(), 8)
            count += 1
            require(0 < tag < 2**29 and count <= 1024 and wire in (0, 1, 2, 5))
            if wire == 0:
                value = integer()
            else:
                size = integer() if wire == 2 else {1: 8, 5: 4}[wire]
                require(size <= len(data) - pos)
                value = data[pos:pos + size]
                pos += size
                if wire != 2:
                    continue
            self.values.setdefault(tag, []).append(value)

    def _one(self, tag, kind, fallback):
        values = self.values.get(tag, [fallback])
        require(len(values) == 1 and isinstance(values[0], kind))
        return values[0]

    def num(self, tag: int, default=None) -> int:
        return self._one(tag, int, default)

    def raw(self, tag: int, default=None) -> bytes:
        return self._one(tag, bytes, default)

    def child(self, tag: int) -> Fields:
        return Fields(self.raw(tag))


class Long(int):
    """An eight-byte unsigned MiExpress integer."""


def event(kind: int, fields: dict) -> bytes:
    def field(tag, value):
        if isinstance(value, bool):
            fmt, value = 1, bytes([value])
        elif isinstance(value, Long):
            fmt, value = 4, struct.pack(">Q", value)
        elif isinstance(value, int):
            fmt, value = 3, struct.pack(">I", value)
        else:
            fmt = 5
        return struct.pack(">HHI", fmt, tag, len(value)) + value

    body = b"".join(field(k, v) for k, v in fields.items())
    return struct.pack(">HHIHHHI", 257, 65535, len(body) + 10, kind, 256, kind, len(body)) + body


class Event:
    def __init__(self, packet: bytes, expected: int):
        require(len(packet) >= 18)
        group, marker, size, kind, sub, code, length = struct.unpack_from(">HHIHHHI", packet)
        require((group, marker, size) == (257, 65535, len(packet) - 8))
        require(kind == expected and sub == 256 and code == expected and length == len(packet) - 18,
                "对方取消了传输或发送了无法识别的消息")
        self.fields = {}
        pos = 18
        while pos < len(packet):
            require(pos + 8 <= len(packet) and len(self.fields) < 64)
            _, tag, n = struct.unpack_from(">HHI", packet, pos)
            pos += 8
            require(pos + n <= len(packet) and tag not in self.fields)
            self.fields[tag] = packet[pos:pos + n]
            pos += n

    def raw(self, tag: int) -> bytes:
        require(tag in self.fields)
        return self.fields[tag]

    def num(self, tag: int) -> int:
        value = self.raw(tag)
        require(len(value) in (1, 2, 4, 8))
        return int.from_bytes(value, "big")


def _cipher(key: bytes | AESGCM) -> AESGCM:
    return key if isinstance(key, AESGCM) else AESGCM(key)


def protect(key: bytes | AESGCM, data: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + _cipher(key).encrypt(nonce, data, None)


def read_protected(key: bytes | AESGCM, data: bytes) -> bytes:
    require(len(data) >= 28)
    return _cipher(key).decrypt(data[:12], data[12:], None)


def file_block(key: bytes | AESGCM, stream: int, offset: int, data: bytes) -> bytes:
    trailer = event(256, {0: b"", 1: stream, 2: Long(offset), 3: len(data)})
    nonce = os.urandom(12)
    ct = _cipher(key).encrypt(nonce, b"".join((data, trailer, struct.pack(">H", len(trailer)))), None)
    # The file channel carries the authentication tag immediately after the nonce.
    mv = memoryview(ct)
    return b"".join((struct.pack(">6xI", 12 + len(ct)), nonce, mv[-16:], mv[:-16]))


async def read_block(reader, key: bytes | AESGCM, stream: int, offset: int) -> bytes:
    n, = struct.unpack(">6xI", await reader.readexactly(10))
    require(30 <= n <= 16 * 1024**2)
    blob = await reader.readexactly(n)
    mv = memoryview(blob)
    ct = b"".join((mv[28:], mv[12:28]))
    data = _cipher(key).decrypt(blob[:12], ct, None)
    pos = len(data) - 2 - int.from_bytes(data[-2:], "big")
    require(pos >= 0)
    trailer = Event(data[pos:-2], 256)
    require((trailer.num(1), trailer.num(2), trailer.num(3)) == (stream, offset, pos),
            "文件数据顺序或长度不符，已停止接收")
    return data[:pos]
