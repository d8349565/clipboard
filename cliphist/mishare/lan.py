"""Pick exactly one private IPv4 interface. No routing changes or port forwarding."""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import os
import struct
from contextlib import asynccontextmanager
from dataclasses import dataclass

import ifaddr
from kcp import KCP
from zeroconf import IPVersion, ServiceInfo, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from .wire import ShareError, require

_SERVICES = ("_lyra-mdns._udp.local.", "_mi-connect._udp.local.")
_LANS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_CONVERSATION = 0x12345678


@dataclass(frozen=True)
class Network:
    name: str
    nic: ipaddress.IPv4Interface

    @property
    def address(self) -> str:
        return str(self.nic.ip)

    def allows(self, host: str) -> bool:
        ip = ipaddress.IPv4Address(host)
        net = self.nic.network
        return ip in net and ip not in (self.nic.ip, net.network_address, net.broadcast_address)


_VIRTUAL_NIC_HINTS = (
    "vmware", "virtual", "vbox", "vpn", "hyper-v", "wsl", "vethernet",
    "docker", "tailscale", "zerotier", "wireguard", "wintun", "utun",
    "tap-windows", "clash", "mihomo", "sing-box", "hamachi", "radmin",
    "bluetooth", "npcap", "loopback",
)


def networks() -> list[Network]:
    result = []
    for adapter in ifaddr.get_adapters():
        for item in adapter.ips:
            if not item.is_IPv4 or not 1 <= item.network_prefix <= 30:
                continue
            nic = ipaddress.IPv4Interface((item.ip, item.network_prefix))
            if any(nic.network.subnet_of(net) for net in _LANS):
                result.append(Network(adapter.nice_name, nic))
    # Windows Mobile Hotspot commonly uses this address on a virtual interface.
    # Retain other private subnets too, since Windows can pick a different one.
    def rank(net):
        lower = net.name.lower()
        virtual = any(hint in lower for hint in _VIRTUAL_NIC_HINTS)
        return net.address != "192.168.137.1", virtual, net.name

    return sorted(result, key=rank)


@dataclass(frozen=True)
class Peer:
    name: str
    host: str
    port: int
    medium: int = 128


def announcement(ident: bytes, name: str, port: int) -> bytes:
    label = name.encode()
    require(len(ident) == 4 and 0 < len(label) <= 48)
    return struct.pack(">BBB4sBBBBB", 0, 0, 21, ident, 1, 1, 128, 2, len(label)) + label + struct.pack(
        ">BBBH", 10, 3, 1, port
    )


def parse_peer(host: str, props: dict) -> Peer | None:
    """Resolve the advertised service port. The DNS SRV port alone isn't sufficient."""
    try:
        data = base64.b64decode(props.get(b"AppData") or b"", validate=True)
        medium = int(props.get(b"MediumType") or b"128")
    except (ValueError, binascii.Error, TypeError):
        return None
    if len(data) < 7 or data[2] not in (1, 2) or medium not in (128, 256):
        return None
    flags = data[1]
    pos = 7 + 2 * (flags & 3).bit_count() + (3 if flags & 4 else 0)
    tags = {}
    while pos + 2 <= len(data):
        k, n = data[pos:pos + 2]
        pos += 2
        if n > len(data) - pos:
            return None
        tags[k] = data[pos:pos + n]
        pos += n
    endpoint = tags.get(10, b"")
    if not (int.from_bytes(tags.get(1, b""), "big") & 128 and len(endpoint) >= 3 and endpoint[0] & 1):
        return None
    port = int.from_bytes(endpoint[1:3], "big")
    name = tags.get(2, b"").decode(errors="replace")
    name = "".join(c for c in name if c.isprintable())[:48] or "小米设备"
    return Peer(name, host, port, medium) if port >= 1024 else None


@asynccontextmanager
async def discover(net: Network, changed):
    zc = AsyncZeroconf(interfaces=[net.address], ip_version=IPVersion.V4Only)
    peers = {}
    pending = {}

    async def resolve(service_type, name):
        info = AsyncServiceInfo(service_type, name)
        peer = None
        try:
            if await info.async_request(zc.zeroconf, 2600):
                for host in info.parsed_addresses(IPVersion.V4Only):
                    if net.allows(host):
                        peer = parse_peer(host, info.properties)
                        if peer:
                            break
        except (OSError, ValueError):
            pass
        update(name, peer)

    def update(name, peer):
        if peer:
            peers[name] = peer
        else:
            peers.pop(name, None)
        changed(list({item.host: item for item in peers.values()}.values()))

    def seen(zeroconf, service_type, name, state_change):
        if name in pending:
            pending.pop(name).cancel()
        if state_change is ServiceStateChange.Removed:
            update(name, None)
        elif len(pending) < 64 and (name in peers or len(peers) < 64):
            task = asyncio.create_task(resolve(service_type, name))
            pending[name] = task
            task.add_done_callback(lambda t: pending.pop(name, None) if pending.get(name) is t else None)

    try:
        browser = AsyncServiceBrowser(zc.zeroconf, list(_SERVICES), handlers=[seen])
        try:
            yield
        finally:
            await browser.async_cancel()
            tasks = list(pending.values())
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await zc.async_close()


@asynccontextmanager
async def visible(net: Network, port: int, name: str):
    token = os.urandom(4)
    ident = token.hex().upper()
    info = ServiceInfo(
        _SERVICES[0], f"{ident}.{_SERVICES[0]}", parsed_addresses=[net.address],
        port=port, server=f"cliphist-{ident.lower()}.local.",
        properties={"AppData": base64.b64encode(announcement(token, name, port)), "MediumType": "128", "CH": "0"},
    )
    async with AsyncZeroconf(interfaces=[net.address], ip_version=IPVersion.V4Only) as zc:
        announced = await zc.async_register_service(info)
        try:
            # Don't report visibility while zeroconf is still scheduling broadcasts.
            await announced
            yield
        finally:
            goodbye = await zc.async_unregister_service(info)
            await goodbye


class Link(asyncio.DatagramProtocol):
    """One KCP control stream. The first valid request fixes its peer endpoint."""
    def __init__(self, accept, remote):
        self.accept = accept
        self.remote = remote
        self.ready = asyncio.Event()
        self.inbox = asyncio.Queue(maxsize=128)
        self.failure = None
        self.loop = asyncio.get_running_loop()
        self.start = self.loop.time()
        self.transport = None
        self.timer = None
        self.stream = KCP(_CONVERSATION, no_delay=True, update_interval=10,
                          no_congestion_control=True, send_window_size=128, receive_window_size=256)
        self.stream.include_outbound_handler(self._output)

    def connection_made(self, transport):
        self.transport = transport
        self.port = transport.get_extra_info("sockname")[1]
        self._update()

    def _output(self, _, packet):
        if self.remote and not self.transport.is_closing():
            self.transport.sendto(packet, self.remote)

    def _now_ms(self) -> int:
        return int((self.loop.time() - self.start) * 1000) & 0xffffffff

    def _update(self):
        self.stream.update(self._now_ms())
        self.timer = self.loop.call_later(.01 if self.remote else .1, self._update)

    def datagram_received(self, data, addr):
        if self.failure or len(data) < 24 or not self.accept(addr[0]):
            return
        if self.remote is not None and addr != self.remote:
            return
        conv, cmd, _, seq = struct.unpack_from("<IBB6xI", data)
        if conv != _CONVERSATION or cmd not in (81, 82, 83, 84):
            return
        just_connected = False
        if self.remote is None:
            if cmd != 81 or seq != 0 or len(data) < 25:
                return
            self.remote = addr
            just_connected = True
            self.ready.set()
        try:
            self.stream.receive(data)
            while self.stream.next_packet_available:
                self.inbox.put_nowait(bytes(self.stream.get_received()))
            # Immediately flush pending ACKs/responses instead of waiting for the next 10-100ms tick.
            self.stream.update(self._now_ms())
            if just_connected and self.timer is not None:
                self.timer.cancel()
                self.timer = self.loop.call_later(.01, self._update)
        except Exception:
            self.error_received(ShareError("网络包异常，请重新连接"))

    def error_received(self, exc):
        self.failure = exc
        self.ready.set()
        if self.inbox.empty():
            self.inbox.put_nowait(None)

    async def read(self):
        if self.failure:
            raise self.failure
        packet = await self.inbox.get()
        if packet is None:
            raise self.failure
        return packet

    def send(self, data):
        require(len(data) <= 65535 and self.stream.get_outbound_packets() < 256, "互传控制通道忙")
        self.stream.enqueue(data)
        self.stream.flush()

    async def drain(self):
        # Allow a final receipt to be acknowledged before releasing the UDP port.
        self.stream.flush()
        deadline = self.loop.time() + 0.8
        while self.stream.get_outbound_packets() and self.loop.time() < deadline:
            await asyncio.sleep(.01)

    def close(self):
        if self.timer is not None:
            self.timer.cancel()
        if self.transport is not None:
            self.transport.close()
        self.stream.include_outbound_handler(lambda *_: None)


@asynccontextmanager
async def link(net: Network, *, target=None, only=None):
    if target:
        require(net.allows(target[0]) and 1024 <= target[1] <= 65535, "设备不在所选局域网内")
    channel = Link(lambda host: net.allows(host) and (not only or host == only), target)
    try:
        await channel.loop.create_datagram_endpoint(lambda: channel, local_addr=(net.address, 0))
        yield channel
    finally:
        channel.close()
