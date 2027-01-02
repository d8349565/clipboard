"""MiExpress invitations, confirmed transfers, and all-or-nothing inbox storage."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import socket
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .lan import link, visible
from .session import APPLICATION, Proxy, receive_channel, session
from .wire import Fields, Long, ShareError, file_block, message, read_block, require

_LIMIT = 100
_TCP_STREAM_LIMIT = 4 * 1024 * 1024
_WRITE_DRAIN_WATERMARK = 1024 * 1024


def _tune_socket(writer) -> None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]')
_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$) *(?:\.|$)", re.I)


@dataclass(frozen=True)
class File:
    name: str
    size: int
    source: Path | bytes | None = None
    digest: str = ""

    @classmethod
    def local(cls, path: Path):
        require(path.is_absolute() and not path.drive.startswith("\\\\") and path.is_file(),
                "请移除失效的文件、网络路径或文件夹后再试")
        return cls(path.name, path.stat().st_size, path)


def validate(files):
    require(1 <= len(files) <= _LIMIT, f"一次可传 1 到 {_LIMIT} 个文件")
    names = set()
    for f in files:
        name = f.name
        require(name and name[-1] not in ". " and len(name.encode()) <= 240
                and not _UNSAFE.search(name) and not _RESERVED.match(name)
                and name.casefold() not in ("desktop.ini", "autorun.inf", "thumbs.db"),
                "文件名无效或过长，请改名后重试")
        require(name.casefold() not in names, "同一批包含重名文件，请分开发送")
        names.add(name.casefold())
        require(0 <= f.size < 2**63)
    return sum(f.size for f in files)


def _manifest(files, label, task):
    items = [{1: f.name, 2: f.size, 3: str(i), 5: "application/octet-stream"}
             for i, f in enumerate(files, 1)]
    return {1: 1, 2: label, 3: task, 5: items, 7: "android.intent.action.SEND", 10: APPLICATION}


def _offered(offer):
    listing = {}
    for raw in offer.values.get(5, []):
        require(isinstance(raw, bytes) and len(listing) < _LIMIT, "文件清单过长")
        entry = Fields(raw)
        token = entry.raw(3)
        require(0 < len(token) <= 256 and token not in listing)
        digest = entry.raw(4, b"").decode("ascii").lower()
        require(not digest or re.fullmatch("[0-9a-f]{64}", digest))
        listing[token] = File(entry.raw(1).decode(), entry.num(2, 0), digest=digest)
    validate(listing.values())
    return listing


async def _request(channel, serial, kind, content):
    payload = message({1: kind, 2: content})
    for off in range(0, len(payload), 960):
        part = payload[off:off + 960]
        channel.post(2, {0: serial, 1: part, 2: off + len(part) < len(payload)})
    reply = await asyncio.wait_for(channel.read(2), 100)
    ack = Fields(reply.raw(1))
    require(ack.num(1) == kind + 1 and reply.num(2) == 0)
    result = ack.child(2)
    require(result.num(1) == serial)
    require(result.num(3, 0) == 0, "对方没有接受文件" if kind == 1 else "手机未确认文件保存成功")
    if kind == 7 and 2 in result.values:
        require(result.raw(2) == content[2])


async def _request_from_phone(channel, kind):
    data = bytearray()
    serial = None
    for _ in range(128):
        part = await asyncio.wait_for(channel.read(2), 20)
        if serial is None:
            serial = part.num(0)
        require(serial == part.num(0))
        data.extend(part.raw(1))
        require(len(data) <= 1024**2 and part.num(2) in (0, 1))
        if not part.num(2):
            envelope = Fields(bytes(data))
            require(envelope.num(1) == kind)
            return envelope.child(2)
    raise ShareError("文件清单过长")


def _respond(channel, kind, serial, ok):
    channel.post(2, {1: message({1: kind, 2: {1: serial, 3: int(not ok)}, 3: 1}), 2: False})


async def send(net, peer, label, files, notify):
    total = validate(files)
    notify("status", "正在连接手机…")
    async with link(net, target=(peer.host, peer.port)) as control:
        async with session(control, label, outgoing=True, medium=peer.medium) as s:
            channel = await asyncio.wait_for(Proxy.connect(s), 12)
            await send_files(net, peer, label, files, total, channel, notify)


async def send_files(net, peer, label, files, total, channel, notify):
    hello = await asyncio.wait_for(channel.read(1), 15)
    port, key, count = hello.num(3), hello.raw(4), hello.num(5)
    require(1024 <= port <= 65535 and len(key) == 16 and 1 <= count <= 8)
    task = str(time.time_ns() // 1_000_000).encode()
    cipher = AESGCM(key)
    with ExitStack() as stack:
        writers = []
        for _ in range(count):
            connect = asyncio.open_connection(
                peer.host, port, local_addr=(net.address, 0), limit=_TCP_STREAM_LIMIT,
            )
            _, writer = await asyncio.wait_for(connect, 10)
            _tune_socket(writer)
            stack.callback(writer.close)
            writers.append(writer)
        notify("status", "等待手机接收…")
        await _request(channel, 1, 1, _manifest(files, label, task))
        sent = 0
        for index, item in enumerate(files, 1):
            channel.post(3, {0: 0, 1: index, 2: Long(item.size), 3: b"",
                             4: item.name.encode(), 5: str(index).encode()})
            ready = await asyncio.wait_for(channel.read(4), 20)
            mode = ready.num(2)
            require(ready.num(1) == index and mode in (1, 2))
            notify("status", f"正在发送 {index}/{len(files)}")
            offset = 0
            source = item.source
            with (source.open("rb", buffering=1024 * 1024) if isinstance(source, Path) else BytesIO(source)) as f:
                lane = 0
                used_lanes = set()
                unflushed = 0
                while True:
                    data = f.read(256 * 1024)
                    require(offset + len(data) <= item.size and (data or offset == item.size),
                            "文件大小已变化，已停止发送")
                    writer = writers[lane]
                    writer.write(file_block(cipher, index, offset, data))
                    used_lanes.add(lane)
                    unflushed += len(data)
                    if not data:
                        for idx in used_lanes:
                            await asyncio.wait_for(writers[idx].drain(), 60)
                        break
                    if (
                        unflushed >= _WRITE_DRAIN_WATERMARK
                        or writer.transport.get_write_buffer_size() >= _WRITE_DRAIN_WATERMARK
                    ):
                        await asyncio.wait_for(writer.drain(), 60)
                        unflushed = 0
                    if mode == 2:
                        lane = (lane + 1) % count
                    offset += len(data)
                    sent += len(data)
                    notify("progress", (sent, total))
            received = await asyncio.wait_for(channel.read(5), 60)
            require(received.num(1) == index and received.num(2) == 1, "手机未确认收件")
        await _request(channel, 2, 7, {1: 2, 2: task})


async def receive(net, label, destination, confirm, notify):
    async with link(net) as control:
        async with visible(net, control.port, label):
            notify("visible", label)
            await asyncio.wait_for(control.ready.wait(), 600)
            require(control.remote, "未能连接到手机")
            host = control.remote[0]
            notify("status", "正在核对收件请求…")
            async with session(control, label, outgoing=False) as s:
                async with receive_channel(s, net) as channel:
                    return await receive_files(net, host, s.peer_name, channel, destination, confirm, notify)


async def receive_files(net, host, name, channel, destination, confirm, notify):
    # The phone may establish TCP before the confirmation. Don't read or save
    # any bytes until the user has reviewed the full list of filenames.
    ready = asyncio.get_running_loop().create_future()
    clients = []

    def connected(reader, writer):
        if writer.get_extra_info("peername")[0] != host or ready.done():
            writer.close()
            return
        _tune_socket(writer)
        clients.append(writer)
        ready.set_result(reader)

    key = os.urandom(16)
    server = await asyncio.start_server(connected, net.address, 0, backlog=2, limit=_TCP_STREAM_LIMIT)
    try:
        port = server.sockets[0].getsockname()[1]
        channel.post(1, {1: 1, 2: 0, 3: port, 4: key, 5: True, 6: False})
        offer = await _request_from_phone(channel, 1)
        listing = _offered(offer)
        total = sum(f.size for f in listing.values())
        accepted = await asyncio.wait_for(confirm(name, host, list(listing.values())), 85)
        if not accepted:
            _respond(channel, 2, 1, False)
            await asyncio.sleep(.15)
            raise ShareError("已拒绝接收")
        destination.mkdir(parents=True, exist_ok=True)
        require(shutil.disk_usage(destination).free > total, "接收文件夹所在磁盘空间不足")
        _respond(channel, 2, 1, True)
        notify("status", "正在接收文件…")
        reader = await asyncio.wait_for(ready, 18)
        with tempfile.TemporaryDirectory(dir=destination, prefix=".cliphist-") as tmp:
            staged = Path(tmp) / "files"
            staged.mkdir()
            await _write_files(channel, reader, listing, staged, key, total, notify)
            end = await _request_from_phone(channel, 7)
            if 2 in end.values:
                require(end.raw(2) == offer.raw(3))
            # A new directory per batch avoids collisions with previous transfers.
            folder = destination / (datetime.now().strftime("%Y-%m-%d %H%M%S") + "-" + secrets.token_hex(3))
            staged.rename(folder)
            _respond(channel, 8, end.num(1, 2), True)
            return folder
    finally:
        server.close()
        for writer in clients:
            writer.close()
        if not ready.done():
            ready.cancel()


async def _write_files(channel, reader, listing, staged, key, total, notify):
    done = 0
    cipher = AESGCM(key)
    while listing:
        meta = await asyncio.wait_for(channel.read(3), 60)
        token, stream = meta.raw(5), meta.num(1)
        require(token in listing)
        item = listing.pop(token)
        require(len(meta.raw(2)) == 8 and meta.num(2) in (item.size, 2**64 - 1))
        path = staged / item.name
        digest = hashlib.sha256() if item.digest else None
        offset = 0
        with path.open("xb", buffering=1024 * 1024) as output:
            channel.post(4, {1: stream, 2: 1})
            while True:
                part = await asyncio.wait_for(read_block(reader, cipher, stream, offset), 60)
                if not part:
                    break
                offset += len(part)
                require(offset <= item.size, "收到的内容超过声明的大小")
                output.write(part)
                if digest is not None:
                    digest.update(part)
                done += len(part)
                notify("progress", (done, total))
        require(offset == item.size and (digest is None or item.digest == digest.hexdigest()),
                "文件没有收全或校验失败，未保留本批文件")
        if os.name == "nt":
            # Keep the Windows downloaded-file warning for untrusted content.
            with open(f"{path}:Zone.Identifier", "w", encoding="ascii") as mark:
                mark.write("[ZoneTransfer]\nZoneId=3\n")
        channel.post(5, {1: stream, 2: 1})
