"""Local protocol checks only. Do not browse, announce, or read the OS clipboard."""
import asyncio
from ipaddress import IPv4Interface
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from cliphist.mishare.lan import Network, Peer, announcement, link, parse_peer
from cliphist.mishare.session import Inbox, Proxy, _payload, receive_channel, session
from cliphist.mishare.transfer import File, receive_files, send, send_files, validate
from cliphist.mishare.wire import Event, Fields, ShareError, event, file_block, message, read_block, read_protected


PC = Network("loopback pc", IPv4Interface("127.0.0.1/8"))
PHONE = Network("loopback phone", IPv4Interface("127.0.0.2/8"))


def test_discovery_separates_hotspot_and_wired_lan():
    import base64
    nic = Network("hotspot", IPv4Interface("192.168.137.1/24"))
    assert nic.allows("192.168.137.23")
    for ip in ("192.168.137.1", "192.168.137.255", "192.168.1.9", "127.0.0.1", "8.8.8.8"):
        assert not nic.allows(ip)
    props = {b"AppData": base64.b64encode(announcement(b"abcd", "ClipHist", 43210))}
    assert parse_peer("192.168.137.8", props) is None
    # Device type phone, flags 0x41, public visibility, service port 32768.
    data = bytes.fromhex("00410100010203040501018002044d6920310a03018000")
    props[b"AppData"] = base64.b64encode(data)
    assert parse_peer("192.168.137.8", props) == Peer("Mi 1", "192.168.137.8", 32768)
    for b in (data[:-1], data.replace(b"\x01\x01\x80", b"\x01\x01\x00"), b"\x00"):
        assert parse_peer("192.168.137.8", {b"AppData": base64.b64encode(b)}) is None


@pytest.mark.parametrize("name", ["..", "../a", r"a\b", "NUL.txt", "A:secret", "hi.", "A\u202etxt", "desktop.ini"])
def test_unsafe_names(name):
    with pytest.raises(ShareError):
        validate([File(name, 1)])


def test_collision_and_packet_checks():
    with pytest.raises(ShareError):
        validate([File("abc", 1), File("ABC", 1)])
    with pytest.raises(ShareError):
        Fields(b"\x0a\x05a")

    async def check():
        key = bytes(range(16))
        block = file_block(key, 1, 0, b"test")
        reader = asyncio.StreamReader()
        reader.feed_data(block[:-1] + bytes([block[-1] ^ 1]))
        with pytest.raises(InvalidTag):
            await read_block(reader, key, 1, 0)
        reader.feed_data(block)
        with pytest.raises(ShareError):
            await read_block(reader, key, 1, 8)
    asyncio.run(check())


async def _phone_upload(pipe, pc, data, notify):
    # The phone-initiated path uses a second KCP control channel.
    token_key = bytes(range(32))
    request = message({1: 7, 2: 1, 3: pipe.number, 4: token_key})
    pipe.tunnel(2, request, lane=True)
    result = await pipe.next(41)
    reply = Fields(_payload(read_protected(pipe.key, result[2:]), 3))
    assert reply.num(1) == 7 and reply.num(5) == 1
    async with link(PHONE, target=(pc.host, reply.num(3))) as media:
        media.send(event(0, {0: reply.num(2), 1: 1, 2: 0xff00}))
        assert Event(await media.read(), 4).num(0) == reply.num(2)
        await send_files(PHONE, pc, "phone", data, validate(data), Inbox(media, token_key), notify)


async def _connect(folder, files, incoming, allow=True):
    notes = []
    def notify(*args):
        notes.append(args)

    async def confirm(name, host, offered):
        assert name == ("phone" if incoming else "pc")
        assert [f.name for f in files] == [f.name for f in offered]
        return allow

    left, right = (PHONE, PC) if incoming else (PC, PHONE)
    async with link(right) as listener:
        peer = Peer("pc" if incoming else "phone", right.address, listener.port)

        async def sender():
            if not incoming:
                await send(left, peer, "pc", files, notify)
                return
            async with link(left, target=(peer.host, peer.port)) as conn:
                async with session(conn, "phone", outgoing=True) as outbound:
                    await _phone_upload(outbound, peer, files, notify)

        async def receiver():
            async with session(listener, peer.name, outgoing=False) as pipe:
                async def take(channel):
                    return await receive_files(right, left.address, pipe.peer_name, channel, folder, confirm, notify)
                if incoming:
                    async with receive_channel(pipe, right) as channel:
                        return await take(channel)
                request = Fields(await pipe.proxy(5))
                assert request.num(2) == pipe.number
                pipe.tunnel(6, message({1: 1, 2: 57, 3: 0}))
                path = await take(Proxy(pipe, 57))
                await listener.drain()
                return path

        results = await asyncio.gather(sender(), receiver(), return_exceptions=True)
        if not allow:
            assert all(isinstance(x, ShareError) for x in results), results
            return
        for value in results:
            if isinstance(value, Exception):
                raise value
        assert ("progress", (validate(files), validate(files))) in notes
        return results[1]


@pytest.mark.parametrize("incoming", [True, False])
def test_lan_batch_roundtrip(tmp_path, incoming):
    data = {"说明.txt": "剪贴板\n".encode(), "empty.bin": b"", "big.bin": bytes(range(256)) * 4200}
    data.update({f"example-{i}.txt": b"file" for i in range(25)})
    files = [File(name, len(body), body) for name, body in data.items()]
    dest = tmp_path / "receive"
    result = asyncio.run(asyncio.wait_for(_connect(dest, files, incoming), 10))
    assert {p.name: p.read_bytes() for p in result.iterdir()} == data
    assert list(dest.iterdir()) == [result]


def test_decline_does_not_create_folder(tmp_path):
    dest = tmp_path / "decline"
    asyncio.run(asyncio.wait_for(_connect(dest, [File("test", 4, b"test")], True, False), 6))
    assert not dest.exists()


def test_incomplete_file_is_discarded_and_existing_file_kept(tmp_path):
    from cliphist.mishare.transfer import _write_files
    from cliphist.mishare.wire import Long
    from tempfile import TemporaryDirectory

    key = bytes(16)
    (tmp_path / "same.txt").write_bytes(b"previous")

    class Partial:
        async def read(self, kind):
            return Event(event(3, {1: 6, 2: Long(10), 5: b"id"}), kind)

        def post(self, kind, fields):
            assert kind == 4

    async def interrupt():
        reader = asyncio.StreamReader()
        reader.feed_data(file_block(key, 6, 0, b"half"))
        reader.feed_eof()
        with TemporaryDirectory(dir=tmp_path) as temp:
            await _write_files(Partial(), reader, {b"id": File("same.txt", 10)}, Path(temp),
                               key, 10, lambda *_: None)

    with pytest.raises(asyncio.IncompleteReadError):
        asyncio.run(interrupt())
    assert [p.read_bytes() for p in tmp_path.iterdir()] == [b"previous"]


def test_manual_contents_and_png(tmp_path):
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImage
    from cliphist.models import ClipboardItem
    from cliphist.ui_mishare import _prepare
    image = QImage(5, 9, QImage.Format_RGB32)
    image.fill(0xff3285f0)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    assert image.save(buf, "BMP")
    path = tmp_path / "source.txt"
    path.write_bytes(b"yes")
    now = ClipboardItem.now_utc()
    text, png, file = _prepare([
        ClipboardItem(now, "html", text="测试", raw_bytes=b"not sent"),
        ClipboardItem(now, "image", raw_bytes=bytes(buf.data())[14:]),
        ClipboardItem(now, "files", file_paths=(str(path), str(path))),
    ])
    assert text.source.decode() == "测试" and text.name.endswith(".txt")
    assert QImage.fromData(png.source, "PNG").size() == image.size()
    assert file.source == path and file.size == 3


def test_panel_send_and_close_no_network(monkeypatch):
    from contextlib import asynccontextmanager
    from PySide6.QtWidgets import QApplication, QPushButton
    from PySide6.QtTest import QTest
    from cliphist import ui_mishare
    from cliphist.models import ClipboardItem
    from cliphist.ui_panel import ClipPanel

    app = QApplication.instance() or QApplication([])
    stopped = []
    visible = set()
    delivered = []
    device = Peer("test 演示", PHONE.address, 26001)

    def wait(condition):
        for _ in range(200):
            QTest.qWait(10)
            if condition():
                return
        pytest.fail("window did not reach the expected state")

    async def publish(net, label, folder, confirm, notify):
        assert net == PC
        visible.add(label)
        try:
            notify("visible", label)
            await asyncio.Future()
        finally:
            visible.remove(label)

    async def transfer(net, peer, label, files, notify):
        assert net == PC
        delivered.append((peer, files[0].source))

    @asynccontextmanager
    async def local_only(net, changed):
        assert net == PC
        changed([device])
        try:
            yield
        finally:
            stopped.append(True)

    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    monkeypatch.setattr(ui_mishare, "discover", local_only)
    monkeypatch.setattr(ui_mishare, "receive", publish)
    monkeypatch.setattr(ui_mishare, "send", transfer)
    panel = ClipPanel(on_activate=lambda *_: pytest.fail("must not activate clipboard"))
    panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="hello")], [])
    panel._apply_filter(reset_selection=True)
    panel._list_all.setCurrentRow(0)
    try:
        panel._btn_send.click()
        dlg = panel.findChild(ui_mishare.ShareDialog)
        wait(lambda: dlg.targets and dlg.advertised)
        assert dlg.targets == [device] and dlg.listing.count() == 1
        assert not delivered and visible == {dlg.label}
        dlg.devices.findChild(QPushButton).click()
        wait(lambda: dlg.phase == "sent" and dlg.advertised)
        assert delivered == [(device, b"hello")] and dlg.action.text() == "完成"
        assert visible == {dlg.label} and not dlg.devices.isVisible()
        dlg.action.click()
        wait(lambda: not visible and not any(w.isVisible() for w in panel.findChildren(ui_mishare.ShareDialog)))
        assert stopped
        panel._btn_share.click()
        d = next(w for w in panel.findChildren(ui_mishare.ShareDialog) if w.isVisible())
        wait(lambda: d.advertised)
        assert not d.items and d.phase == "idle" and visible == {d.label}
        assert d.home_toggle.text() == "隐藏本机" and d.footer.isHidden()
        assert "本机可见" in d.hint.text() and d.action.text() == "选择文件发送"
        d.home_toggle.click()
        wait(lambda: not visible and not d.workers)
        assert d.home_toggle.text() == "开启接收" and d.hint.text() == "本机已隐藏"
        d.home_toggle.click()
        wait(lambda: d.advertised)
        d.visible_until = 0
        d._tick()
        wait(lambda: not visible and not d.workers)
        assert d.action.isVisible() and d.home_toggle.text() == "开启接收"
        d.close()
    finally:
        for w in panel.findChildren(ui_mishare.ShareDialog):
            w._shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_home_pending_visibility_can_be_cancelled(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from cliphist import ui_mishare
    from cliphist.ui_panel import ClipPanel

    async def starting(*_):
        await asyncio.Future()

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    monkeypatch.setattr(ui_mishare, "receive", starting)
    panel = ClipPanel(on_activate=None)
    panel._btn_share.click()
    d = panel._share_dialog
    picked = []
    monkeypatch.setattr(d, "_pick", lambda: picked.append(True))
    try:
        app.processEvents()
        assert d.home_toggle.text() == "取消" and "正在开启" in d.hint.text()
        assert d.home_toggle.isVisible() and not d.advertised
        geometry = d.size(), d.action.geometry(), d.home_toggle.geometry()
        d.home_toggle.click()
        for _ in range(200):
            QTest.qWait(10)
            if not d.workers:
                break
        assert not d.workers and d.home_toggle.text() == "开启接收"
        assert geometry == (d.size(), d.action.geometry(), d.home_toggle.geometry())
        d.action.click()
        assert picked == [True] and not d.workers
    finally:
        d._shutdown()
        d.close()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_receive_window_decline_then_accept_loopback(tmp_path, monkeypatch):
    """Use the real receiver, replacing only the LAN advertisement with a local queue."""
    import base64
    from concurrent.futures import ThreadPoolExecutor
    import queue
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from cliphist import ui_mishare
    from cliphist.ui_panel import ClipPanel
    from cliphist.mishare import lan

    app = QApplication.instance() or QApplication([])
    notices = queue.Queue()
    active = set()
    files = [File("example.txt", 4, b"test")]

    class LocalDiscovery:
        def __init__(self, interfaces, ip_version):
            assert interfaces == [PC.address]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def async_register_service(self, info):
            assert info.type == "_lyra-mdns._udp.local."
            assert info.parsed_addresses() == [PC.address]
            payload = base64.b64decode(info.properties[b"AppData"])
            assert payload[:3] == b"\x00\x00\x15"
            assert payload[7:11] == b"\x01\x01\x80\x02"
            name = payload[12:12 + payload[11]].decode()
            assert payload[-5:-2] == b"\x0a\x03\x01"
            assert int.from_bytes(payload[-2:], "big") == info.port
            active.add(info.port)
            notices.put(Peer(name, PC.address, info.port))
            return asyncio.sleep(0)

        async def async_unregister_service(self, info):
            active.remove(info.port)
            return asyncio.sleep(0)

    async def upload(peer):
        async with link(PHONE, target=(peer.host, peer.port)) as conn:
            async with session(conn, "test phone", outgoing=True) as remote:
                await _phone_upload(remote, peer, files, lambda *_: None)

    def wait(test):
        for _ in range(450):
            QTest.qWait(10)
            if test():
                return
        pytest.fail("receiver did not reach the expected state")

    monkeypatch.setattr(lan, "AsyncZeroconf", LocalDiscovery)
    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    monkeypatch.setattr(ui_mishare.QStandardPaths, "writableLocation", lambda *_: str(tmp_path))
    panel = ClipPanel(on_activate=None)
    panel._btn_share.click()
    dlg = panel._share_dialog
    folder = dlg.folder
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        for accepted in (False, True):
            wait(lambda: dlg.advertised and not notices.empty())
            peer = notices.get_nowait()
            assert peer.name == dlg.label and peer.port in active
            task = executor.submit(lambda: asyncio.run(asyncio.wait_for(upload(peer), 8)))
            wait(lambda: dlg.phase == "confirm" or task.done())
            if task.done():
                task.result()
            assert not folder.exists() and dlg.action.text() == "接收"
            assert dlg.listing.count() == 1 and dlg.cancel.text() == "拒绝"
            if accepted:
                dlg.action.click()
                wait(lambda: dlg.phase == "saved" and task.done())
                task.result()
                assert (dlg.saved / files[0].name).read_bytes() == b"test"
            else:
                dlg.cancel.click()
                wait(lambda: dlg.phase == "idle" and task.done())
                with pytest.raises(ShareError):
                    task.result()
                assert not folder.exists()
        wait(lambda: dlg.advertised)
        dlg.close()
        wait(lambda: panel._share_dialog is None and not active)
    finally:
        if panel._share_dialog:
            panel._share_dialog._shutdown()
        executor.shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()
