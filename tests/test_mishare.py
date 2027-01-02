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


def test_networks_deprioritizes_common_virtual_and_vpn_adapters(monkeypatch):
    from types import SimpleNamespace
    from cliphist.mishare import lan

    def fake_adapter(name, ip, prefix=24):
        return SimpleNamespace(
            nice_name=name,
            ips=[SimpleNamespace(is_IPv4=True, ip=ip, network_prefix=prefix)],
        )

    monkeypatch.setattr(
        lan.ifaddr,
        "get_adapters",
        lambda: [
            fake_adapter("vEthernet (WSL)", "172.25.0.1", 20),
            fake_adapter("Clash Meta Tunnel", "198.18.0.1", 16),
            fake_adapter("Tailscale", "10.10.0.1", 24),
            fake_adapter("DockerNAT", "10.0.75.1", 24),
            fake_adapter("WLAN", "192.168.1.50", 24),
            fake_adapter("Microsoft Wi-Fi Direct Virtual Adapter", "192.168.137.1", 24),
        ],
    )
    ordered = lan.networks()
    assert [n.address for n in ordered[:2]] == ["192.168.137.1", "192.168.1.50"]


def test_one_click_row_send_auto_sends_to_remembered_device_and_saves_prefs(monkeypatch):
    from contextlib import asynccontextmanager
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from cliphist import ui_mishare
    from cliphist.models import ClipboardItem
    from cliphist.ui_panel import ClipPanel

    app = QApplication.instance() or QApplication([])
    saved_prefs = []
    delivered = []
    phone_a = Peer("Redmi Note", PHONE.address, 26002)
    phone_b = Peer("Xiaomi 15", "127.0.0.3", 26003)

    def wait(condition):
        for _ in range(200):
            QTest.qWait(10)
            if condition():
                return
        pytest.fail("window did not reach expected state")

    async def publish(net, label, folder, confirm, notify):
        notify("visible", label)
        await asyncio.Future()

    async def transfer(net, peer, label, files, notify):
        delivered.append((peer, files[0].source))

    @asynccontextmanager
    async def local_only(net, changed):
        changed([phone_a, phone_b])
        yield

    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    monkeypatch.setattr(ui_mishare, "discover", local_only)
    monkeypatch.setattr(ui_mishare, "receive", publish)
    monkeypatch.setattr(ui_mishare, "send", transfer)

    panel = ClipPanel(
        on_activate=lambda *_: pytest.fail("must not activate clipboard"),
        share_device_name="Xiaomi 15",
        share_device_host=phone_b.host,
        share_network_address=PC.address,
        on_share_prefs_changed=lambda *args: saved_prefs.append(args),
    )
    panel.resize(640, 620)
    panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="quick-payload").prepared()], [])
    panel._apply_filter(reset_selection=True)
    panel.show()
    app.processEvents()
    try:
        assert "Xiaomi 15" in panel._btn_send.text()
        rect = panel._list_all.visualItemRect(panel._list_all.item(0))
        send_pos = QPointF(panel._list_all.viewport().width() - 58, rect.center().y())

        # Ctrl+click on inline send zone must NOT trigger sending (multi-select safe).
        QTest.mouseClick(panel._list_all.viewport(), Qt.LeftButton, Qt.ControlModifier, pos=send_pos.toPoint())
        assert panel._share_dialog is None

        # Plain click on inline send icon auto-sends to matched (name + host) device.
        QTest.mouseClick(panel._list_all.viewport(), Qt.LeftButton, pos=send_pos.toPoint())

        dlg = panel._share_dialog
        assert dlg is not None
        wait(lambda: dlg.phase == "sent")
        assert delivered == [(phone_b, b"quick-payload")]
        assert dlg._auto_close_left == 3
        assert "自动关闭" in dlg.hint.text()

        # Calling _tick() repeatedly right after completion must NOT flash-close (< 1s bug regression).
        for _ in range(5):
            dlg._tick()
        assert dlg.isVisible() and dlg.phase == "sent" and dlg._auto_close_left >= 2

        # Hiding ClipPanel must NOT kill the independent ShareDialog.
        panel.hide()
        app.processEvents()
        assert dlg.isVisible()

        dlg.reject()
        wait(lambda: panel._share_dialog is None)
    finally:
        if panel._share_dialog:
            panel._share_dialog._shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_auto_send_blocks_untrusted_ip_change_duplicate_names_and_respects_enter_focus(monkeypatch):
    from contextlib import asynccontextmanager
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QPushButton
    from cliphist import ui_mishare
    from cliphist.models import ClipboardItem
    from cliphist.ui_panel import ClipPanel

    app = QApplication.instance() or QApplication([])
    delivered = []
    peers_to_emit = []

    def wait(condition):
        for _ in range(200):
            QTest.qWait(10)
            if condition():
                return
        pytest.fail("window did not reach expected state")

    async def publish(net, label, folder, confirm, notify):
        notify("visible", label)
        await asyncio.Future()

    async def transfer(net, peer, label, files, notify):
        delivered.append(peer)

    @asynccontextmanager
    async def local_only(net, changed):
        changed(list(peers_to_emit))
        yield

    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    monkeypatch.setattr(ui_mishare, "discover", local_only)
    monkeypatch.setattr(ui_mishare, "receive", publish)
    monkeypatch.setattr(ui_mishare, "send", transfer)

    item = ClipboardItem(ClipboardItem.now_utc(), "text", text="secret").prepared()
    panel = ClipPanel(
        on_activate=lambda *_: None,
        share_device_name="Xiaomi 15",
        share_device_host="127.0.0.9",  # trusted IP
    )
    try:
        # Case 1: Same device name, DIFFERENT IP on shared LAN -> must NOT auto-send.
        peers_to_emit[:] = [Peer("Xiaomi 15", "127.0.0.88", 26010)]
        panel._open_share_items([item], quick=True)
        dlg = panel._share_dialog
        wait(lambda: bool(dlg.targets))
        assert delivered == []
        assert "地址与上次不同" in dlg.status.text()
        dlg.reject()
        wait(lambda: panel._share_dialog is None)

        # Case 2: Two phones with same name -> must NOT auto-send; Tab/Enter clicks focused 2nd button!
        p1 = Peer("Xiaomi 15", "127.0.0.9", 26011)
        p2 = Peer("Xiaomi 15", "127.0.0.10", 26012)
        peers_to_emit[:] = [p1, p2]
        panel._open_share_items([item], quick=True)
        dlg = panel._share_dialog
        wait(lambda: len(dlg.targets) == 2)
        assert delivered == []
        assert "2 台名为" in dlg.status.text()

        # Focus the SECOND peer's Send button and press Enter -> must send to p2, NOT p1.
        buttons = dlg.devices.findChildren(QPushButton)
        assert len(buttons) == 2
        buttons[1].setFocus()
        app.processEvents()
        QTest.keyClick(buttons[1], Qt.Key_Return)
        wait(lambda: dlg.phase == "sent")
        assert delivered == [p2]
        dlg.reject()
        wait(lambda: panel._share_dialog is None)
    finally:
        if panel._share_dialog:
            panel._share_dialog._shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_share_dialog_drag_drop_files_and_idle_send_latest_and_copy_saved(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from cliphist import ui_mishare
    from cliphist.models import ClipboardItem
    from cliphist.ui_panel import ClipPanel

    app = QApplication.instance() or QApplication([])
    delivered = []
    phone = Peer("Xiaomi 15", PHONE.address, 26004)

    def wait(condition):
        for _ in range(200):
            QTest.qWait(10)
            if condition():
                return
        pytest.fail("window did not reach expected state")

    async def publish(net, label, folder, confirm, notify):
        notify("visible", label)
        await asyncio.Future()

    async def transfer(net, peer, label, files, notify):
        delivered.append([f.name for f in files])

    @asynccontextmanager
    async def local_only(net, changed):
        changed([phone])
        yield

    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    monkeypatch.setattr(ui_mishare, "discover", local_only)
    monkeypatch.setattr(ui_mishare, "receive", publish)
    monkeypatch.setattr(ui_mishare, "send", transfer)

    dropped_file = tmp_path / "photo.txt"
    dropped_file.write_text("from-drop", encoding="utf-8")

    panel = ClipPanel(
        on_activate=lambda *_: None,
        share_device_name="Xiaomi 15",
        share_device_host=phone.host,
    )
    panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="latest-clip").prepared()], [])
    try:
        # 1. Idle dialog shows 1-click "发最新：…" button and supports drag-and-drop
        panel._open_share(False)
        dlg = panel._share_dialog
        wait(lambda: dlg.advertised)
        assert dlg.send_latest.isVisible()
        assert "latest-clip" in dlg.send_latest.text()

        # Drop a local file directly onto ShareDialog -> auto-sends to preferred device
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(dropped_file))])
        drop = QDropEvent(QPointF(100, 100), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        dlg.dropEvent(drop)
        assert drop.isAccepted()
        wait(lambda: dlg.phase == "sent")
        assert delivered == [["photo.txt"]]

        # 2. Verify saved-screen 1-click copy action (explicit user click copies text)
        received_dir = tmp_path / "rx_batch"
        received_dir.mkdir()
        (received_dir / "note.txt").write_text("hello from phone", encoding="utf-8")
        dlg.saved = received_dir
        dlg.offer_files = [File("note.txt", 16)]
        dlg._screen("saved", icon="success", title="接收完成", hint="saved", files=dlg.offer_files, primary="打开文件夹", secondary="完成")
        assert dlg.copy_saved.isVisible() and dlg.copy_saved.text() == "复制文字"
        copied_texts = []
        monkeypatch.setattr(QApplication, "clipboard", lambda: type("C", (), {"setText": lambda self, t: copied_texts.append(t)})())
        dlg.copy_saved.click()
        assert copied_texts == ["hello from phone"]
        assert dlg.copy_saved.text() == "已复制"

        dlg.reject()
        wait(lambda: panel._share_dialog is None)
    finally:
        if panel._share_dialog:
            panel._share_dialog._shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_tray_share_actions_work_without_showing_panel(monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QApplication
    from cliphist.models import ClipboardItem
    from cliphist.qt_app import ClipHistApp
    from cliphist.settings import AppSettings
    from cliphist.store import ClipboardHistory

    app = QApplication.instance() or QApplication([])
    opened = []
    host = ClipHistApp.__new__(ClipHistApp)
    host.settings = AppSettings(share_device_name="Xiaomi 15")
    host.history = ClipboardHistory(10)
    host._act_tray_send_latest = QAction("placeholder")
    host._sync_panel_data = lambda: None
    host.panel = SimpleNamespace(
        _open_share_items=lambda items, *, quick=False, pick_on_open=False: opened.append((items, quick, pick_on_open))
    )

    host._sync_tray_share_actions()
    assert not host._act_tray_send_latest.isEnabled()

    latest = ClipboardItem(ClipboardItem.now_utc(), "text", text="send me right now").prepared()
    host.history.add(latest)
    host._sync_tray_share_actions()
    assert host._act_tray_send_latest.isEnabled()
    assert "Xiaomi 15" in host._act_tray_send_latest.text()

    host._tray_send_latest()
    host._tray_open_share_receive()
    host._tray_open_share_files()
    assert opened == [
        ([latest], True, False),
        ([], False, False),
        ([], True, True),
    ]
    app.processEvents()


def test_explorer_context_menu_cli_ipc_and_multi_file_batching(tmp_path, monkeypatch):
    import ctypes
    from types import SimpleNamespace
    import run as run_module
    from cliphist import shell_menu, win_listener
    from cliphist.qt_app import ClipHistApp
    from cliphist.settings import AppSettings

    # 1. Command-line parser handles single, repeated, and leading-dash filenames
    f1 = tmp_path / "photo 1.jpg"
    f2 = tmp_path / "--report.pdf"
    f1.write_bytes(b"img")
    f2.write_bytes(b"pdf")
    parsed = run_module._parse_send_file_args(["--send-file", str(f1), "--send-file", str(f2)])
    assert parsed == [str(f1.resolve()), str(f2.resolve())]

    # 2. Shell menu command & dynamic device label (including '&' escaping)
    cmd = shell_menu.build_shell_menu_command()
    assert '--send-file "%1"' in cmd
    assert shell_menu.menu_label_for_device("") == "用小米互传发送到手机"
    assert shell_menu.menu_label_for_device("Xiaomi 15") == "用小米互传发给 Xiaomi 15"
    assert shell_menu.menu_label_for_device("Tom & Jerry") == "用小米互传发给 Tom && Jerry"

    # 3. WM_COPYDATA in win_listener decodes JSON array (preserving \u2028) and rejects unrelated dwData
    import json
    events = []
    listener = win_listener.ClipboardListener(events.append)
    special = str(tmp_path / "line\u2028sep.txt")
    payload = json.dumps([str(f1), special], ensure_ascii=False).encode("utf-8")
    buf = ctypes.create_string_buffer(payload, len(payload))
    cds = win_listener._COPYDATASTRUCT(
        dwData=win_listener.COPYDATA_SEND_FILES,
        cbData=len(payload),
        lpData=ctypes.cast(buf, ctypes.c_void_p),
    )
    assert listener._wnd_proc(100, win_listener.WM_COPYDATA, 0, ctypes.addressof(cds)) == 1
    assert events == [win_listener.SendFilesEvent(paths=(str(f1), special))]

    wrong = win_listener._COPYDATASTRUCT(
        dwData=0x1234,
        cbData=len(payload),
        lpData=ctypes.cast(buf, ctypes.c_void_p),
    )
    assert listener._wnd_proc(100, win_listener.WM_COPYDATA, 0, ctypes.addressof(wrong)) == 0
    assert len(events) == 1

    # 4. ClipHistApp coalesces parallel Explorer invocations and merges late arrivals during search
    opened = []
    started = []
    refreshed = []

    class DummySignal:
        def __init__(self):
            self.slots = []
        def connect(self, fn):
            self.slots.append(fn)

    host = ClipHistApp.__new__(ClipHistApp)
    host._closing = False
    host.settings = AppSettings(share_device_name="Xiaomi 15")
    host._pending_shell_send_paths = []
    host._shell_send_timer = SimpleNamespace(start=lambda: started.append(True))
    host.tray = SimpleNamespace(showMessage=lambda *_: None)
    host.panel = SimpleNamespace(
        _share_dialog=None,
        _open_share_items=lambda items, *, quick=False, pick_on_open=False: opened.append((items, quick)),
    )

    host._handle_event(win_listener.SendFilesEvent(paths=(str(f1), str(tmp_path / "missing.txt"))))
    host._handle_event(win_listener.SendFilesEvent(paths=(str(f2), str(f1))))
    assert len(started) == 2

    host._flush_shell_send_files()
    assert len(opened) == 1
    batch_items, quick = opened[0]
    assert quick is True
    assert len(batch_items) == 1
    assert batch_items[0].item_type == "files"
    assert batch_items[0].file_paths == (str(f1.resolve()), str(f2.resolve()))

    # Late file arrives while dialog is in search phase -> merged into existing batch without dropping
    f3 = tmp_path / "late.png"
    f3.write_bytes(b"png")
    fake_dlg = SimpleNamespace(
        isVisible=lambda: True,
        pending=None,
        phase="search",
        items=list(batch_items),
        quick_target="",
        _auto_sent=False,
        _refresh=lambda: refreshed.append(True),
        raise_=lambda: None,
        activateWindow=lambda: None,
        became_idle=DummySignal(),
        finished=DummySignal(),
    )
    host.panel._share_dialog = fake_dlg
    host._handle_event(win_listener.SendFilesEvent(paths=(str(f3),)))
    host._flush_shell_send_files()
    assert refreshed == [True]
    assert fake_dlg.items[0].file_paths == (str(f1.resolve()), str(f2.resolve()), str(f3.resolve()))

    # File arrives while dialog is actively sending -> NOT dropped, stays queued until idle
    f4 = tmp_path / "queued.bin"
    f4.write_bytes(b"bin")
    fake_dlg.phase = "sending"
    host._handle_event(win_listener.SendFilesEvent(paths=(str(f4),)))
    host._flush_shell_send_files()
    assert host._pending_shell_send_paths == [str(f4.resolve())]
    assert len(fake_dlg.became_idle.slots) == 1


def test_shell_menu_registry_roundtrip_isolated_key(monkeypatch):
    import os
    from cliphist import shell_menu

    if os.name != "nt":
        pytest.skip("Windows registry only")

    test_key = r"Software\Classes\*\shell\ClipHistMiShareTestTemp"
    monkeypatch.setattr(shell_menu, "_SHELL_KEY_PATH", test_key)
    monkeypatch.setattr(shell_menu, "_COMMAND_KEY_PATH", test_key + r"\command")

    try:
        shell_menu.set_shell_menu_enabled(False)
        assert not shell_menu.is_shell_menu_enabled()

        shell_menu.set_shell_menu_enabled(True, device_name="Xiaomi 15")
        assert shell_menu.is_shell_menu_enabled()

        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_key) as k:
            assert winreg.QueryValueEx(k, "")[0] == "用小米互传发给 Xiaomi 15"
            assert winreg.QueryValueEx(k, "MultiSelectModel")[0] == "Player"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_key + r"\command") as ck:
            assert '--send-file "%1"' in winreg.QueryValueEx(ck, "")[0]

        shell_menu.update_shell_menu_label("Redmi K80")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_key) as k:
            assert winreg.QueryValueEx(k, "")[0] == "用小米互传发给 Redmi K80"

        shell_menu.set_shell_menu_enabled(False)
        assert not shell_menu.is_shell_menu_enabled()
    finally:
        shell_menu.set_shell_menu_enabled(False)


def test_received_share_files_are_added_to_clipboard_history_and_persisted(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from cliphist import ui_mishare
    from cliphist.persistence import AsyncSQLiteHistoryStore
    from cliphist.qt_app import ClipHistApp
    from cliphist.store import ClipboardHistory
    from cliphist.ui_panel import ClipPanel

    app = QApplication.instance() or QApplication([])

    # 1. ClipHistApp._record_received_share_files adds to history + SQLite even when monitoring is paused
    f1 = tmp_path / "from_phone_1.jpg"
    f2 = tmp_path / "from_phone_2.pdf"
    f1.write_bytes(b"jpg-bytes")
    f2.write_bytes(b"pdf-bytes")

    events = []
    refreshed = []
    db_path = str(tmp_path / "rx_history.sqlite3")
    store = AsyncSQLiteHistoryStore(db_path)

    host = ClipHistApp.__new__(ClipHistApp)
    host._closing = False
    host.paused = True  # Explicit user receive must still enter history even while paused.
    host.history = ClipboardHistory(20)
    host._persistence_enabled = True
    host._store = store
    host._pending_inserts = {}
    host._bridge = SimpleNamespace(event=SimpleNamespace(emit=events.append))
    host._schedule_panel_refresh = lambda: refreshed.append(True)
    host._notify_error = lambda *args: pytest.fail(f"unexpected error: {args}")

    try:
        assert host._record_received_share_files([str(f1), str(f2), str(tmp_path / "missing.txt")]) is True
        assert refreshed == [True]
        items = host.history.items()
        assert len(items) == 1
        assert items[0].item_type == "files"
        assert items[0].file_paths == (str(f1.resolve()), str(f2.resolve()))

        host._finish_pending_inserts()
        persisted = store.call("load_recent_slim", 10)
        assert len(persisted) == 1
        assert persisted[0].item_type == "files"
        assert persisted[0].file_paths == (str(f1.resolve()), str(f2.resolve()))
    finally:
        store.close()

    # 2. ShareDialog._finish("saved") triggers ClipPanel on_share_received and shows history hint
    received_batches = []
    monkeypatch.setattr(ui_mishare, "networks", lambda: [PC])
    receive_calls = 0

    async def complete_once(net, label, folder, confirm, notify):
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return tmp_path
        await asyncio.Future()

    monkeypatch.setattr(ui_mishare, "receive", complete_once)

    panel = ClipPanel(
        on_activate=lambda *_: pytest.fail("must not touch OS clipboard"),
        on_share_received=lambda paths: (received_batches.append(paths), True)[1],
    )
    try:
        panel._open_share(False)
        dlg = panel._share_dialog
        assert dlg is not None
        dlg.offer_files = [File(f1.name, 9), File(f2.name, 9)]

        for _ in range(200):
            QTest.qWait(10)
            if dlg.phase == "saved":
                break
        assert dlg.phase == "saved"
        assert received_batches == [[str(f1), str(f2)]]
        assert "最近记录" in dlg.hint.text()

        dlg.reject()
        for _ in range(200):
            QTest.qWait(10)
            if panel._share_dialog is None:
                break
        assert panel._share_dialog is None
    finally:
        if panel._share_dialog:
            panel._share_dialog._shutdown()
        panel.close()
        panel.deleteLater()
        app.processEvents()
