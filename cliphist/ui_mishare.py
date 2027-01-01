"""A manual, short-lived transfer window. It never opens the system clipboard."""
from __future__ import annotations

import asyncio
import math
import secrets
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from PySide6.QtCore import QBuffer, QIODevice, QSize, QStandardPaths, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

from .mishare.lan import discover, networks
from .mishare.transfer import File, receive, send, validate
from .mishare.wire import ShareError, require
from .themes import dialog_styles, theme_colors
from .ui_icons import control_icon, type_icon


_DEVICE = 'ClipHist-' + secrets.token_hex(2).upper()


def _size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:g} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _prepare(items):
    from .ui_panel import _qimage_from_dib

    files = []
    paths = set()
    for i, item in enumerate(items, 1):
        if item.item_type == "files":
            require(item.file_paths, "这条记录没有可发送的文件")
            for raw in item.file_paths:
                path = Path(raw)
                if path not in paths:
                    files.append(File.local(path))
                    paths.add(path)
        elif item.item_type == "image":
            image = _qimage_from_dib(item.raw_bytes or b"")
            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            require(image is not None and image.save(buf, "PNG"), "无法读取这张图片，请重新复制")
            data = bytes(buf.data())
            files.append(File(f"截图-{i}.png", len(data), data))
        elif item.item_type in ("text", "html", "rtf") and item.text:
            data = item.text.encode("utf-8")
            files.append(File(f"文字-{i}.txt", len(data), data))
        else:
            raise ShareError("所选内容无法发送，请选择文字、图片或本地文件")
    validate(files)
    return files


class _Work(QThread):
    """Run network I/O off the GUI thread. Choices travel back to the asyncio loop."""
    update = Signal(str, object)

    def __init__(self, parent, incoming):
        super().__init__(parent)
        self.net = parent.network
        self.incoming = incoming
        self.items = [] if incoming else list(parent.items)
        self.label = parent.label
        self.folder = parent.folder
        self.task = None
        self.choice = None
        self.last_progress = 0
        self.result = None

    def notify(self, kind, value):
        if kind == "progress":
            now = time.monotonic()
            if now - self.last_progress < .12 and value[0] < value[1]:
                return
            self.last_progress = now
        self.update.emit(kind, value)

    def answer(self, value):
        future = self.choice
        if future is not None and not future.done():
            try:
                future.get_loop().call_soon_threadsafe(lambda: None if future.done() else future.set_result(value))
            except RuntimeError:
                pass  # An expired invitation can finish while the user is clicking.

    def stop(self):
        if self.isInterruptionRequested():
            return
        self.requestInterruption()
        task = self.task
        if task is not None and not task.done():
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # The worker has already closed its event loop.

    async def _confirm(self, name, host, files):
        self.choice = asyncio.get_running_loop().create_future()
        self.notify("offer", (name, host, files))
        return await self.choice

    async def _transfer(self):
        self.task = asyncio.current_task()
        if self.isInterruptionRequested():
            raise asyncio.CancelledError
        if self.incoming:
            return await receive(self.net, self.label, self.folder, self._confirm, self.notify)

        files = _prepare(self.items)
        self.notify("files", files)
        self.choice = asyncio.get_running_loop().create_future()
        async with discover(self.net, lambda peers: self.notify("peers", peers)):
            peer = await asyncio.wait_for(self.choice, 600)
        self.choice = None
        await send(self.net, peer, self.label, files, self.notify)

    def run(self):
        try:
            saved = asyncio.run(self._transfer())
            self.result = ("saved", saved) if saved else ("sent", None)
        except asyncio.CancelledError:
            self.result = ("cancel", None)
        except ShareError as exc:
            self.result = ("error", str(exc))
        except TimeoutError:
            self.result = ("error", "等待超时，请检查所选网络和手机的互传可见范围")
        except InvalidTag:
            self.result = ("error", "数据校验失败，已停止互传")
        except PermissionError:
            self.result = ("error", "无法访问文件或网络，请检查文件权限和专用网络设置")
        except (OSError, asyncio.IncompleteReadError):
            self.result = ("error", "传输中断，请检查文件和局域网连接后重试")
        except Exception as exc:
            self.result = ("error", f"互传未完成（{type(exc).__name__}），请重试")


def _label(text="", style=""):
    label = QLabel(text)
    label.setObjectName(style)
    label.setTextFormat(Qt.PlainText)
    return label


def _button(text, callback, style=""):
    button = QPushButton(text)
    button.setObjectName(style)
    button.setCursor(Qt.PointingHandCursor)
    button.setAutoDefault(False)
    button.setMinimumHeight(36)
    button.clicked.connect(callback)
    return button


def _ellipsize(label, text, width):
    label.setToolTip(text)
    label.setText(label.fontMetrics().elidedText(text, Qt.ElideMiddle, width))
    label.setAccessibleName(text)


class ShareDialog(QDialog):
    """A visible window owns both directions. No receiver lives in the tray."""

    def __init__(self, panel, items=()):
        super().__init__(panel)
        self.setWindowTitle("小米互传")
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setProperty("frameless", True)
        self.setFixedWidth(464)
        self.label = _DEVICE
        self.folder = Path(QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)) / "ClipHist 互传"
        self.items = list(items)
        self.network = getattr(panel, "_share_network", None)
        self.workers = {}
        self.phase = "idle"
        self.pending = None
        self.files = []
        self.targets = []
        self.remaining = 600
        self.offer_files = []
        self.chosen = None
        self.saved = None
        self.visible_until = time.monotonic() + 600
        self.advertised = False
        self.listener_error = ""
        self.colors = theme_colors(panel._theme_mode)
        self._build(panel._theme_mode)
        self.load_timer = QTimer(self, interval=100)
        self.load_timer.timeout.connect(self._load)
        self.clock = QTimer(self, interval=1000)
        self.clock.timeout.connect(self._tick)
        self.clock.start()
        QApplication.instance().aboutToQuit.connect(self._shutdown)
        self._refresh()

    def _icon(self, key, color="accent", size=20):
        label = _label()
        label.setPixmap(type_icon(key, self.colors[color], size, self.devicePixelRatioF()))
        label.setAlignment(Qt.AlignCenter)
        return label

    def _build(self, theme):
        c = self.colors
        self.setStyleSheet(dialog_styles(theme) + f"""
            QFrame#shareCard {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 14px; }}
            QLabel#brand {{ color: {c['text']}; font-size: 16px; font-weight: 600; }}
            QLabel#heading {{ color: {c['text']}; font-size: 20px; font-weight: 600; }}
            QLabel#strong {{ font-weight: 600; }}
            QLabel#minor, QLabel#foot {{ color: {c['muted']}; font-size: 13px; }}
            QLabel#foot {{ font-size: 12px; }}
            QFrame#localDevice {{ background: {c['surface_alt']}; border-radius: 12px; }}
            QFrame#localDevice QLabel#heading {{ font-size: 19px; }}
            QPushButton#visibility {{ background: {c['surface']}; color: {c['accent']};
                font-size: 13px; padding: 4px 10px; border: 1px solid {c['border']}; }}
            QPushButton#visibility:hover, QPushButton#visibility:focus {{
                border-color: {c['accent']}; background: {c['hover']}; }}
            QPushButton#visibility:pressed {{ background: {c['selection']}; }}
            QFrame#rule {{ background: {c['rule']}; border: none; }}
            QFrame#files {{ background: {c['surface_alt']}; border: 0; border-radius: 10px; }}
            QScrollArea, QWidget#targets, QListWidget {{ border: none; background: transparent; }}
            QListWidget::item {{ padding: 4px 0; }}
            QPushButton#subtle, QPushButton#secondary, QToolButton#network {{
                border: 1px solid transparent; background: transparent;
                color: {c['muted']}; font-size: 13px; padding: 3px 6px; }}
            QPushButton#secondary {{ color: {c['accent']}; }}
            QPushButton#subtle:hover, QPushButton#secondary:hover, QToolButton#network:hover {{
                background: {c['selection']}; color: {c['accent']}; }}
            QPushButton#subtle:pressed, QPushButton#secondary:pressed, QToolButton#network:pressed {{
                background: {c['outline']}; }}
            QPushButton#subtle:focus, QPushButton#secondary:focus, QToolButton#network:focus {{
                border-color: {c['accent']}; }}
            QToolButton#network {{ padding-right: 15px; }}
            QToolButton#network::menu-indicator {{ subcontrol-origin: padding;
                subcontrol-position: center right; right: 5px; }}
            QPushButton#settingsBtnPrimary:focus {{ border: 2px solid {c['text']}; padding: 6px 13px; }}
            QProgressBar {{ background: {c['border']}; border-radius: 3px; border: 0; }}
            QProgressBar::chunk {{ background: {c['accent']}; border-radius: 3px; }}
            QMenu {{ background: {c['surface']}; border: 1px solid {c['border']}; padding: 5px; }}
            QMenu::item {{ padding: 7px 14px 7px 26px; border-radius: 5px; }}
            QMenu::item:selected {{ background: {c['selection']}; }}
            QMenu::separator {{ height: 1px; background: {c['rule']}; margin: 4px; }}
        """)
        shell = QVBoxLayout(self)
        shell.setContentsMargins(16, 12, 16, 20)
        self.card = QFrame()
        self.card.setObjectName("shareCard")
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(25)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(19, 37, 65, 52))
        self.card.setGraphicsEffect(shadow)
        shell.addWidget(self.card)
        root = QVBoxLayout(self.card)
        root.setContentsMargins(20, 12, 20, 10)
        root.setSpacing(0)
        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(self._icon("share"))
        header.addWidget(_label("小米互传", "brand"), 1)
        self.options = QToolButton()
        self.options.setObjectName("network")
        self.options.setAccessibleName("切换互传网络")
        self.options.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.options.setPopupMode(QToolButton.InstantPopup)
        self.options.setIcon(control_icon("network", c["muted"]))
        self.options.setIconSize(QSize(16, 16))
        self.options.setMinimumHeight(32)
        self.options.setCursor(Qt.PointingHandCursor)
        self.menu = QMenu(self.options)
        self.options.setMenu(self.menu)
        header.addWidget(self.options)
        close = _button("", self.reject, "subtle")
        close.setAccessibleName("关闭小米互传")
        close.setToolTip("关闭窗口并停止互传（Esc）")
        close.setIcon(control_icon("close", c["muted"]))
        close.setFixedWidth(34)
        header.addWidget(close)
        root.addLayout(header)
        root.addSpacing(12)

        self.summary = QFrame()
        summary = QHBoxLayout(self.summary)
        summary.setSpacing(12)
        self.badge = _label()
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.setFixedSize(52, 52)
        summary.addWidget(self.badge)
        captions = QVBoxLayout()
        captions.setSpacing(3)
        self.title = _label(style="heading")
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.hint = _label(style="minor")
        self.hint.setWordWrap(True)
        captions.addWidget(self.title)
        subline = QHBoxLayout()
        subline.setSpacing(6)
        self.live_dot = _label()
        self.live_dot.setFixedSize(8, 8)
        subline.addWidget(self.live_dot)
        subline.addWidget(self.hint, 1)
        captions.addLayout(subline)
        summary.addLayout(captions, 1)
        self.home_toggle = _button("取消", self._toggle_visibility, "visibility")
        self.home_toggle.setFixedWidth(82)
        summary.addWidget(self.home_toggle)
        root.addWidget(self.summary)
        self.filebox = QFrame()
        self.filebox.setObjectName("files")
        file_layout = QVBoxLayout(self.filebox)
        file_layout.setContentsMargins(12, 8, 12, 8)
        self.listing = QListWidget()
        self.listing.setSelectionMode(QListWidget.NoSelection)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listing.setTextElideMode(Qt.ElideMiddle)
        self.listing.setIconSize(QSize(18, 18))
        self.listing.setAccessibleName("传输文件")
        file_layout.addWidget(self.listing)
        root.addWidget(self.filebox)

        self.device_bar = QWidget()
        bar = QHBoxLayout(self.device_bar)
        bar.setContentsMargins(0, 10, 0, 0)
        self.section = _label("发送到", "strong")
        bar.addWidget(self.section, 1)
        self.refresh = _button("重新搜索", self._refresh, "secondary")
        self.refresh.setIcon(control_icon("refresh", c["accent"]))
        self.refresh.setIconSize(QSize(14, 14))
        bar.addWidget(self.refresh)
        root.addWidget(self.device_bar)
        self.devices = QScrollArea()
        self.devices.setWidgetResizable(True)
        self.devices.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        root.addWidget(self.devices)
        self.status = _label(style="minor")
        self.status.setWordWrap(True)
        self.status.setContentsMargins(0, 8, 0, 8)
        root.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1000)
        root.addWidget(self.progress)

        self.buttons = QWidget()
        actions = QHBoxLayout(self.buttons)
        actions.setContentsMargins(0, 16, 0, 4)
        actions.setSpacing(10)
        self.pick = _button("选择文件发送", self._pick)
        self.pick.setIcon(control_icon("folder", c["accent"]))
        self.cancel = _button("取消", self._cancel)
        self.action = _button("完成", self._go, "settingsBtnPrimary")
        self.action.setMinimumWidth(90)
        actions.addWidget(self.pick)
        self.confirm_note = _label("接收文件前需确认", "minor")
        actions.addWidget(self.confirm_note)
        actions.addStretch()
        actions.addWidget(self.cancel)
        actions.addWidget(self.action)
        root.addWidget(self.buttons)
        self.footer = QWidget()
        bottom = QVBoxLayout(self.footer)
        bottom.setContentsMargins(0, 12, 0, 0)
        bottom.setSpacing(0)
        line = QFrame()
        line.setObjectName("rule")
        line.setFixedHeight(1)
        bottom.addWidget(line)
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 5, 0, 0)
        footer.setSpacing(6)
        footer.addWidget(self._icon("computer", "muted", 16))
        self.detail = _label(style="foot")
        self.detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        footer.addWidget(self.detail, 1)
        self.toggle = _button("隐藏本机", self._toggle_visibility, "secondary")
        footer.addWidget(self.toggle)
        bottom.addLayout(footer)
        root.addWidget(self.footer)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and event.position().y() < 62 and self.windowHandle():
            if self.windowHandle().startSystemMove():
                return
        super().mousePressEvent(event)

    def _headline(self, icon, title, hint):
        home = self.phase == "idle"
        self.home_toggle.setVisible(home)
        self.live_dot.setVisible(home)
        self.summary.setVisible(bool(title))
        if not title:
            return
        self.summary.setObjectName("localDevice" if home else "transferSummary")
        margins = (14, 15, 14, 15) if home else (0, 2, 0, 14)
        self.summary.layout().setContentsMargins(*margins)
        self.summary.style().unpolish(self.summary)
        self.summary.style().polish(self.summary)
        c = self.colors
        tone = "online" if icon == "success" else "accent"
        self.badge.setPixmap(type_icon(icon, c[tone], 30, self.devicePixelRatioF()))
        self.badge.setStyleSheet(f"background:{c['selection' if home else 'surface_alt']}; border-radius: 12px;")
        _ellipsize(self.title, title, 196 if home else 312)
        self.hint.setText(hint)

    def _show_files(self, files):
        self.filebox.setVisible(bool(files))
        self.listing.clear()
        for f in files:
            ext = Path(f.name).suffix.lower()
            kind = "image" if ext in (".png", ".jpg", ".webp", ".jpeg") else "text" if ext == ".txt" else "file"
            row = QListWidgetItem(control_icon(kind, self.colors["accent"]), f"{f.name}    ·    {_size(f.size)}")
            row.setToolTip(f.name)
            self.listing.addItem(row)
        self.listing.setFixedHeight(min(len(files), 4) * max(30, self.listing.sizeHintForRow(0)))
        self.listing.setFocusPolicy(Qt.StrongFocus if len(files) > 4 else Qt.NoFocus)

    def _show_peers(self, peers):
        if peers and self.targets == peers and self.devices.widget() is not None:
            return
        self.targets = peers
        area = QWidget()
        area.setObjectName("targets")
        rows = QVBoxLayout(area)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        for peer in peers:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 4, 0)
            row.setSpacing(12)
            row.addWidget(self._icon("phone", "accent", 26))
            labels = QVBoxLayout()
            labels.setSpacing(2)
            name = _label(style="strong")
            _ellipsize(name, peer.name, 230)
            labels.addWidget(name)
            labels.addWidget(_label(peer.host, "minor"))
            row.addLayout(labels, 1)
            button = _button("发送", lambda checked=False, p=peer: self._send(p), "settingsBtnPrimary")
            button.setAccessibleName(f"发送到 {peer.name}，{peer.host}")
            button.setIcon(control_icon("send", self.colors["accent_text"]))
            row.addWidget(button)
            rows.addLayout(row)
        area.setMinimumHeight(64 * len(peers))
        self.devices.setWidget(area)
        self.devices.setFixedHeight(64 * min(3, len(peers)))
        self.devices.setVisible(bool(peers))
        self._status("" if peers else "正在搜索设备…")
        self._resize()

    def _resize(self):
        center = self.geometry().center()
        self.card.layout().activate()
        self.adjustSize()
        if self.isVisible():
            bounds = self.screen().availableGeometry()
            rect = self.geometry()
            rect.moveCenter(center)
            self.move(max(bounds.left(), min(rect.left(), bounds.right() - rect.width())),
                      max(bounds.top(), min(rect.top(), bounds.bottom() - rect.height())))

    def _status(self, message):
        self.status.setVisible(bool(message))
        self.status.setText(message)

    def _screen(self, phase, *, title="", icon="computer", hint="", status="", files=(),
                primary="", secondary="", pick=""):
        self.phase = phase
        self.targets = []
        home = phase == "idle"
        self.footer.setVisible(not home)
        self.confirm_note.setVisible(home)
        self.status.setContentsMargins(0, 14 if home else 8, 0, 2 if home else 8)
        self.action.setIcon(control_icon("send", self.colors["accent_text"]) if home else QIcon())
        self.action.setToolTip("")
        self._headline(icon, title, hint)
        self._show_files(files)
        if home:
            self._home_hint()
        else:
            self._status(status)
        self.progress.hide()
        self.device_bar.setVisible(phase == "search")
        self.devices.hide()
        self.buttons.setVisible(bool(primary or secondary or pick))
        for btn, text in ((self.action, primary), (self.cancel, secondary), (self.pick, pick)):
            btn.setVisible(bool(text))
            btn.setText(text)
        self.options.setEnabled(phase not in ("sending", "confirm", "receiving"))
        self._tick()
        self._resize()

    def _refresh(self, checked=False, *, selected=None):
        # A network change must not leave a receiver active on the old subnet.
        self.load_timer.stop()
        if selected is not None:
            self.network = selected
        if self.workers:
            self.pending = "refresh"
            self._screen("refresh", status="正在刷新设备…")
            for worker in self.workers.values():
                worker.stop()
            return
        try:
            available = networks()
        except OSError:
            available = []
        if self.network not in available:
            self.network = available[0] if available else None
        self.menu.clear()
        for net in available:
            label = "移动热点" if net.address == "192.168.137.1" else net.name
            item = self.menu.addAction(f"{label}    {net.address}")
            item.setCheckable(True)
            item.setChecked(self.network == net)
            item.triggered.connect(lambda checked=False, n=net: self._refresh(selected=n))
        if available:
            self.menu.addSeparator()
        self.menu.addAction("刷新网络", self._refresh)
        self.advertised = False
        self.listener_error = ""
        self.options.setText("移动热点" if self.network and self.network.address == "192.168.137.1" else "局域网")
        if not self.network:
            self.options.setText("选择网络")
            self.options.setToolTip("刷新网络")
            self._screen("error", title="未连接局域网", hint="请连接路由器或打开电脑移动热点。", primary="重新检测")
            return
        self.parent()._share_network = self.network
        self.options.setToolTip(f"{self.network.name}   {self.network.address}\n点击切换网络")
        self._listen()
        if self.items:
            self.files = []
            self.targets = []
            self._screen("prepare", status="正在准备所选内容…")
            self.deadline = time.monotonic() + 15
            self._load()
        else:
            self._home()

    def _home(self):
        if self.listener_error:
            self._screen("error", title="暂时无法接收", hint=self.listener_error,
                         primary="重试", pick="选择文件发送")
        else:
            self._screen("idle", title=self.label, primary="选择文件发送")

    def _home_hint(self):
        if self.visible_until <= time.monotonic():
            self._status("手机暂时无法发现本机，仍可从电脑发送文件。")
        elif self.advertised:
            self._status("手机分享文件时，点「小米互传」再选择上方电脑。")
        else:
            self._status("手机可连同一路由器，也可以连电脑热点。")

    def _load(self):
        for i, item in enumerate(self.items):
            if item.item_type == "image" and item.needs_blob_load:
                item = self.parent()._ensure_blobs(item)
                self.items[i] = item
                if item.needs_blob_load:
                    if time.monotonic() >= self.deadline or self.parent()._blob_load_failed(item):
                        self.load_timer.stop()
                        self._screen("error", title="图片未能加载", hint="请重试或重新复制图片。", primary="重试")
                    else:
                        self.load_timer.start()
                    return
        self.load_timer.stop()
        self._launch(False)

    def _pick(self):
        from .models import ClipboardItem
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要发送的文件")
        if paths and self.phase not in ("confirm", "receiving"):
            self.items = [ClipboardItem(ClipboardItem.now_utc(), "files", file_paths=tuple(paths))]
            self._refresh()

    def _launch(self, incoming):
        worker = _Work(self, incoming)
        self.workers["receive" if incoming else "send"] = worker
        worker.update.connect(self._event)
        worker.finished.connect(self._finish)
        worker.start()

    def _listen(self):
        if (self.visible_until > time.monotonic() and self.network and not self.pending
                and "receive" not in self.workers and not self.listener_error):
            self._launch(True)

    def _tick(self):
        if self.phase == "search" and not self.targets and time.monotonic() - self.search_started >= 4:
            self._status("请在手机上打开「小米互传」，设为「所有人可见」。仍找不到手机时，请检查右上角的网络。")
        previous = self.remaining
        self.remaining = max(0, math.ceil(self.visible_until - time.monotonic()))
        busy = self.phase in ("sending", "confirm", "receiving", "refresh", "declining")
        if not self.remaining and "receive" in self.workers and not busy:
            self.workers["receive"].stop()
            self.advertised = False
        self.toggle.setVisible(bool(self.network) and not busy and not (
            self.phase == "error" and (self.listener_error or not self.remaining)))
        button = "取消" if self.phase == "idle" else "取消开启"
        if not self.network:
            text = "未连接网络"
        elif busy:
            text = "请核对来源后再接收" if self.phase == "confirm" else "仅限本次传输"
        elif not self.remaining or self.listener_error:
            text = "本机已隐藏" if not self.listener_error else "暂时无法被发现"
            button = "开启接收"
        elif self.advertised:
            identity = "" if self.phase == "idle" else f"{self.label}   "
            text = f"{identity}本机可见  {self.remaining // 60:02d}:{self.remaining % 60:02d}"
            button = "隐藏本机"
        else:
            text = "正在开启接收…"
        if self.phase == "idle":
            self.hint.setText(text)
            self.home_toggle.setText(button)
            tone = "online" if self.advertised else "accent" if self.remaining else "disabled"
            if self.live_dot.property("tone") != tone:
                self.live_dot.setProperty("tone", tone)
                self.live_dot.setStyleSheet(f"background: {self.colors[tone]}; border-radius: 4px;")
            if bool(previous) != bool(self.remaining):
                self._home_hint()
        self.toggle.setText(button)
        self.detail.setText(text)
        self.detail.setToolTip(self.listener_error or "关闭窗口后停止互传。免登录模式下，请核对设备名称和地址。")

    def _toggle_visibility(self):
        if self.remaining and not self.listener_error:
            self.visible_until = 0
            self.advertised = False
            if "receive" in self.workers:
                self.workers["receive"].stop()
        else:
            self.visible_until = time.monotonic() + 600
            self.listener_error = ""
            self._listen()
        self._tick()

    def _event(self, kind, value):
        worker = self.sender()
        if (self.pending or worker not in self.workers.values() or worker.isInterruptionRequested()):
            return
        if kind == "visible":
            self.advertised = True
            if self.phase == "idle":
                self._home_hint()
            self._tick()
        elif kind == "offer":
            if self.phase in ("sending", "receiving", "confirm") or time.monotonic() >= self.visible_until:
                worker.answer(False)
                return
            name, host, files = value
            self.offer_files = files
            self.load_timer.stop()
            if "send" in self.workers:
                self.workers["send"].stop()
            self._screen("confirm", icon="phone", title=name, hint=f"{host}   请求发送文件",
                         files=files, status=f"共 {len(files)} 个文件，{_size(validate(files))}。保存到下载目录下的「ClipHist 互传」。",
                         primary="接收", secondary="拒绝")
            self.action.setToolTip(str(self.folder))
            self.cancel.setFocus()
            self.raise_()
        elif kind == "files" and self.phase == "prepare":
            self.files = value
            self.search_started = time.monotonic()
            self._screen("search", files=value, status="正在搜索设备…")
        elif kind == "peers" and self.phase == "search":
            self._show_peers(value)
        elif kind == "status" and (not worker.incoming or self.phase in ("idle", "receiving")):
            self._status(value)
        elif kind == "progress":
            done, total = value
            self.progress.show()
            self.progress.setValue(done * 1000 // max(1, total))
            self._status(f"{_size(done)} / {_size(total)}")

    def _send(self, peer):
        if self.phase != "search" or peer not in self.targets or self.pending:
            return
        self.chosen = peer
        if "receive" in self.workers:
            self.workers["receive"].stop()
            self.advertised = False
        self._screen("sending", icon="phone", title=peer.name, hint=peer.host,
                     files=self.files, status="正在连接手机…", secondary="取消发送")
        self.workers["send"].answer(peer)

    def _go(self):
        if self.phase == "idle":
            self._pick()
        elif self.phase == "saved":
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.saved))):
                self._status(f"请在文件管理器中打开 {self.saved}")
        elif self.phase == "sent":
            self.reject()
        elif self.phase == "error":
            self._refresh()
        elif self.phase == "confirm":
            self._screen("receiving", title="正在接收", hint="请保持网络连接。", files=self.offer_files,
                         status="等待手机发送…", secondary="取消接收")
            self.workers["receive"].answer(True)

    def _cancel(self):
        if self.phase == "confirm":
            self.phase = "declining"
            self.action.setEnabled(False)
            self.cancel.setEnabled(False)
            self.workers["receive"].answer(False)
        else:
            self.reject()

    def _finish(self):
        worker = self.sender()
        incoming = worker.incoming
        state, result = worker.result
        del self.workers["receive" if incoming else "send"]
        worker.deleteLater()
        if incoming:
            self.advertised = False
        if self.pending:
            if not self.workers:
                pending, self.pending = self.pending, None
                if pending == "close":
                    super().reject()
                else:
                    self._refresh()
            return
        if incoming and self.phase == "declining":
            self.action.setEnabled(True)
            self.cancel.setEnabled(True)
            self._refresh()
            return
        if state == "cancel":
            if incoming and self.phase != "sending":
                self._listen()
            return
        if state == "error":
            if incoming and self.phase not in ("confirm", "receiving"):
                self.listener_error = result
                if self.phase == "idle":
                    self._home()
                self._tick()
                return
            if incoming:
                self.items = []
            self._screen("error", title="接收未完成" if incoming else "发送未完成",
                         hint=result, primary="重试", secondary="关闭")
        elif state == "saved":
            self.saved = result
            self.items = []
            self.files = []
            self._screen("saved", icon="success", title="接收完成",
                         hint="文件已保存到「下载 / ClipHist 互传」。", files=self.offer_files,
                         primary="打开文件夹", secondary="完成")
        elif state == "sent":
            self.items = []
            self._screen("sent", icon="success", title="发送成功", hint=f"{self.chosen.name} 已接收",
                         files=self.files, primary="完成", pick="继续发送")
            self.files = []
        self._listen()

    def reject(self):
        self.load_timer.stop()
        self.clock.stop()
        if self.workers:
            self.pending = "close"
            self.setEnabled(False)
            for worker in self.workers.values():
                worker.stop()
        else:
            super().reject()

    def _shutdown(self):
        for worker in self.workers.values():
            worker.stop()
        for worker in self.workers.values():
            worker.wait()
