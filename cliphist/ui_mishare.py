"""A manual, short-lived transfer window. It never opens the system clipboard."""
from __future__ import annotations

import asyncio
import math
import secrets
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from PySide6.QtCore import (
    QBuffer, QIODevice, QMimeData, QSize, QStandardPaths, Qt, QThread, QTimer, QUrl, Signal,
)
from PySide6.QtGui import QColor, QCursor, QDesktopServices, QGuiApplication, QIcon, QImage
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QDialog, QFileDialog, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

from .mishare.lan import _VIRTUAL_NIC_HINTS, discover, networks
from .mishare.transfer import File, receive, send, validate
from .mishare.wire import ShareError, require
from .themes import dialog_styles, theme_colors
from .ui_icons import control_icon, type_icon


_DEVICE = "ClipHist-" + secrets.token_hex(2).upper()
_IMAGE_EXTS = frozenset((".png", ".jpg", ".jpeg", ".webp", ".bmp"))


def _size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:g} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _item_brief(item) -> str:
    if item.item_type == "image":
        return "截图"
    if item.item_type == "files":
        paths = item.file_paths or ()
        if not paths:
            return "文件"
        name = Path(paths[0]).name or paths[0]
        if len(name) > 12:
            name = name[:11].rstrip() + "…"
        return f"{name} +{len(paths) - 1}" if len(paths) > 1 else name
    text = " ".join((item.text or "").split())
    if not text:
        return "内容"
    return text[:12].rstrip() + "…" if len(text) > 12 else text


def _prepare(items, cached_png_paths: dict[str, Path] | None = None):
    from .models import content_fingerprint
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
            reused_path = None
            if cached_png_paths:
                cand = cached_png_paths.get(content_fingerprint(item))
                if cand is not None:
                    try:
                        if cand.is_file():
                            reused_path = cand
                    except OSError:
                        reused_path = None
            if reused_path is not None:
                try:
                    data = reused_path.read_bytes()
                except OSError:
                    reused_path = None
            if reused_path is None:
                image = _qimage_from_dib(item.raw_bytes or b"")
                buf = QBuffer()
                buf.open(QIODevice.WriteOnly)
                # quality=75 produces lossless PNGs roughly 2x faster than Qt default compression.
                require(image is not None and image.save(buf, "PNG", 75), "无法读取这张图片，请重新复制")
                data = bytes(buf.data())
            files.append(File(f"截图-{i}.png", len(data), data))
        elif item.item_type in ("text", "html", "rtf") and item.text:
            data = item.text.encode("utf-8")
            files.append(File(f"文字-{i}.txt", len(data), data))
        else:
            raise ShareError("所选内容无法发送，请选择文字、图片或本地文件")
    validate(files)
    return files


def _is_sendable(item) -> bool:
    if item is None:
        return False
    if item.item_type == "files":
        return bool(item.file_paths)
    if item.item_type == "image":
        return bool(item.raw_bytes or item.raw_size)
    if item.item_type in ("text", "html", "rtf"):
        return bool(item.text)
    return False


class _Work(QThread):
    """Run network I/O off the GUI thread. Choices travel back to the asyncio loop."""
    update = Signal(str, object)

    def __init__(self, parent, incoming):
        super().__init__(parent)
        self.net = parent.network
        self.incoming = incoming
        self.items = [] if incoming else list(parent.items)
        self.cached_png_paths = {} if incoming else dict(parent._cached_png_paths())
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

        files = _prepare(self.items, self.cached_png_paths)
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
    became_idle = Signal()

    def __init__(self, panel, items=(), *, quick_target: str = "", pick_on_open: bool = False):
        super().__init__(panel)
        self.setWindowTitle("小米互传")
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setProperty("frameless", True)
        self.setAcceptDrops(True)
        self.setFixedWidth(464)
        self.label = _DEVICE
        self.folder = Path(QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)) / "ClipHist 互传"
        self.items = list(items)
        self.quick_target = (quick_target or "").strip()
        self._auto_sent = False
        self._auto_close_at = 0.0
        self._auto_close_left = 0
        self._transfer_started = 0.0
        self._available_networks = []
        self._alt_network = None
        self._drop_hover = False
        self.network = getattr(panel, "_share_network", None)
        self._preferred_network_addr = getattr(panel, "_share_network_address", "") or ""
        self._preferred_device = getattr(panel, "_share_device_name", "") or ""
        self._preferred_device_host = getattr(panel, "_share_device_host", "") or ""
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
        if pick_on_open and not self.items:
            QTimer.singleShot(0, self._pick)

    def _cached_png_paths(self) -> dict[str, Path]:
        parent = self.parent()
        store = getattr(parent, "_image_drag_store", None) if parent is not None else None
        if store is None:
            return {}
        if hasattr(store, "ready_png_paths"):
            return store.ready_png_paths()
        files = getattr(store, "_files", None)
        return files if isinstance(files, dict) else {}

    def _latest_clipboard_item(self):
        parent = self.parent()
        if parent is None:
            return None
        getter = getattr(parent, "_get_latest_clipboard_item", None)
        if callable(getter):
            try:
                cand = getter()
                if _is_sendable(cand):
                    return cand
            except Exception:
                pass
        items = getattr(parent, "_all_items", None)
        if not items:
            return None
        for item in items[:5]:
            if _is_sendable(item):
                return item
        return None

    def _icon(self, key, color="accent", size=20):
        label = _label()
        label.setPixmap(type_icon(key, self.colors[color], size, self.devicePixelRatioF()))
        label.setAlignment(Qt.AlignCenter)
        return label

    def _build(self, theme):
        c = self.colors
        self.setStyleSheet(dialog_styles(theme) + f"""
            QFrame#shareCard {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 14px; }}
            QFrame#shareCard[dropActive="true"] {{ border: 2px dashed {c['accent']}; background: {c['hover']}; }}
            QLabel#brand {{ color: {c['text']}; font-size: 16px; font-weight: 600; }}
            QLabel#heading {{ color: {c['text']}; font-size: 20px; font-weight: 600; }}
            QLabel#strong {{ font-weight: 600; }}
            QLabel#preferredBadge {{ background: {c['selection']}; color: {c['accent']};
                font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 4px; }}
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
        self.listing.itemDoubleClicked.connect(self._open_listed_file)
        file_layout.addWidget(self.listing)
        root.addWidget(self.filebox)

        self.device_bar = QWidget()
        bar = QHBoxLayout(self.device_bar)
        bar.setContentsMargins(0, 10, 0, 0)
        self.section = _label("发送到", "strong")
        bar.addWidget(self.section, 1)
        self.switch_manual = _button("手动选设备", self._cancel_quick_target, "secondary")
        self.switch_manual.hide()
        bar.addWidget(self.switch_manual)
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

        self.alt_net_btn = _button("", self._switch_alt_network, "secondary")
        self.alt_net_btn.setIcon(control_icon("network", c["accent"]))
        self.alt_net_btn.setIconSize(QSize(14, 14))
        self.alt_net_btn.hide()
        root.addWidget(self.alt_net_btn, 0, Qt.AlignLeft)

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
        self.send_latest = _button("发最新记录", self._send_latest)
        self.send_latest.setIcon(control_icon("send", c["accent"]))
        self.send_latest.hide()
        self.copy_saved = _button("复制到剪贴板", self._copy_saved_files)
        self.copy_saved.setIcon(control_icon("clipboard", c["accent"]))
        self.copy_saved.hide()
        self.cancel = _button("取消", self._cancel)
        self.action = _button("完成", self._go, "settingsBtnPrimary")
        self.action.setMinimumWidth(90)
        actions.addWidget(self.pick)
        actions.addWidget(self.send_latest)
        actions.addWidget(self.copy_saved)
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

    def showEvent(self, event):
        super().showEvent(event)
        parent = self.parentWidget()
        if parent is None or not parent.isVisible():
            cursor = QCursor.pos()
            screen = QGuiApplication.screenAt(cursor) or QGuiApplication.primaryScreen()
            if screen is None:
                return
            area = screen.availableGeometry()
            cx = area.left() + (area.width() - self.width()) // 2
            cy = area.top() + (area.height() - self.height()) // 2
            self.move(
                max(area.left(), min(cx, area.right() - self.width() + 1)),
                max(area.top(), min(cy, area.bottom() - self.height() + 1)),
            )

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            focused = self.focusWidget()
            if isinstance(focused, QAbstractButton) and focused.isVisible() and focused.isEnabled():
                focused.click()
                return
            if self.phase == "search" and self.targets:
                self._send(self.targets[0])
                return
            if self.phase == "sent":
                self.reject()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if self._auto_close_at > 0.0:
            self._cancel_auto_close()
        if event.button() == Qt.LeftButton and event.position().y() < 62 and self.windowHandle():
            if self.windowHandle().startSystemMove():
                return
        super().mousePressEvent(event)

    def _can_accept_drop(self) -> bool:
        return self.phase in ("idle", "sent", "saved", "error") and not self.pending

    def _set_drop_active(self, active: bool) -> None:
        if self._drop_hover == active:
            return
        self._drop_hover = active
        self.card.setProperty("dropActive", active)
        self.card.style().unpolish(self.card)
        self.card.style().polish(self.card)

    @staticmethod
    def _local_drop_paths(mime: QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        paths: list[str] = []
        for u in mime.urls():
            if not u.isLocalFile():
                continue
            raw = u.toLocalFile()
            try:
                if Path(raw).is_file():
                    paths.append(raw)
            except OSError:
                continue
        return paths

    def dragEnterEvent(self, event):
        if self._can_accept_drop() and self._local_drop_paths(event.mimeData()):
            self._cancel_auto_close()
            self._set_drop_active(True)
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event):
        self._set_drop_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._set_drop_active(False)
        if not self._can_accept_drop():
            event.ignore()
            return
        paths = self._local_drop_paths(event.mimeData())
        if not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        from .models import ClipboardItem
        self.items = [ClipboardItem(ClipboardItem.now_utc(), "files", file_paths=tuple(paths))]
        self.quick_target = self._preferred_device
        self._auto_sent = False
        self._refresh()

    def _cancel_auto_close(self):
        if self._auto_close_at > 0.0 or self._auto_close_left > 0:
            self._auto_close_at = 0.0
            self._auto_close_left = 0
            if self.phase == "sent" and self.chosen is not None:
                self.hint.setText(f"{self.chosen.name} 已接收")

    def _cancel_quick_target(self):
        self.quick_target = ""
        self.switch_manual.hide()
        if self.phase == "search":
            self._status("" if self.targets else "正在搜索设备…")

    def _open_listed_file(self, row_item: QListWidgetItem):
        if self.phase != "saved" or self.saved is None:
            return
        name = row_item.toolTip()
        if not name:
            return
        target = self.saved / name
        try:
            exists = target.is_file()
        except OSError:
            exists = False
        if exists:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _copy_saved_files(self):
        if self.phase != "saved" or self.saved is None or not self.offer_files:
            return
        paths: list[Path] = []
        for f in self.offer_files:
            candidate = self.saved / f.name
            try:
                if candidate.is_file():
                    paths.append(candidate)
            except OSError:
                continue
        if not paths:
            self._status("文件已移动或删除，无法复制。")
            return
        clipboard = QApplication.clipboard()
        if len(paths) == 1:
            p = paths[0]
            ext = p.suffix.lower()
            if ext in _IMAGE_EXTS:
                try:
                    img = QImage(str(p))
                except Exception:
                    img = QImage()
                if not img.isNull():
                    mime = QMimeData()
                    mime.setImageData(img)
                    mime.setUrls([QUrl.fromLocalFile(str(p))])
                    clipboard.setMimeData(mime)
                    self._mark_copied()
                    return
            if ext == ".txt":
                try:
                    if p.stat().st_size <= 512 * 1024:
                        clipboard.setText(p.read_text(encoding="utf-8"))
                        self._mark_copied()
                        return
                except (OSError, UnicodeDecodeError):
                    pass
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
        clipboard.setMimeData(mime)
        self._mark_copied()

    def _mark_copied(self):
        self.copy_saved.setText("已复制")
        self.copy_saved.setIcon(control_icon("success", self.colors["online"]))

    def _copy_saved_label(self) -> str:
        if len(self.offer_files) == 1:
            ext = Path(self.offer_files[0].name).suffix.lower()
            if ext in _IMAGE_EXTS:
                return "复制图片"
            if ext == ".txt":
                return "复制文字"
        return "复制文件"

    def _send_latest(self):
        latest = self._latest_clipboard_item()
        if latest is None or self.phase in ("confirm", "receiving", "sending"):
            return
        self._cancel_auto_close()
        self.items = [latest]
        self.quick_target = self._preferred_device
        self._auto_sent = False
        self._refresh()

    def _remember_share_prefs(self, device_name: str = "", device_host: str = "", network_addr: str = "") -> None:
        if device_name:
            self._preferred_device = device_name
        if device_host:
            self._preferred_device_host = device_host
        if network_addr:
            self._preferred_network_addr = network_addr
        parent = self.parent()
        if parent is not None and hasattr(parent, "_update_share_prefs"):
            parent._update_share_prefs(
                self._preferred_device,
                self._preferred_network_addr,
                self._preferred_device_host,
            )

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
        clickable = self.phase == "saved"
        for f in files:
            ext = Path(f.name).suffix.lower()
            kind = "image" if ext in _IMAGE_EXTS else "text" if ext == ".txt" else "file"
            row = QListWidgetItem(control_icon(kind, self.colors["accent"]), f"{f.name}    ·    {_size(f.size)}")
            row.setToolTip(f.name)
            self.listing.addItem(row)
        self.listing.setCursor(Qt.PointingHandCursor if clickable else Qt.ArrowCursor)
        self.listing.setFixedHeight(min(len(files), 4) * max(30, self.listing.sizeHintForRow(0)))
        self.listing.setFocusPolicy(Qt.StrongFocus if len(files) > 4 else Qt.NoFocus)

    def _ordered_peers(self, peers):
        pref = self._preferred_device
        pref_host = self._preferred_device_host
        if not pref:
            return list(peers)
        return sorted(
            peers,
            key=lambda p: (
                p.name.casefold() != pref.casefold(),
                bool(pref_host) and p.host != pref_host,
                p.name != pref,
            ),
        )

    def _can_auto_send_peer(self, peer) -> bool:
        # In account-free mode, only auto-send when the device matches the remembered IP
        # or we are on our own Windows Mobile Hotspot (192.168.137.1).
        if self.network is not None and self.network.address == "192.168.137.1":
            return True
        return bool(self._preferred_device_host and peer.host == self._preferred_device_host)

    def _show_peers(self, peers):
        ordered = self._ordered_peers(peers)
        auto_guard_notice = ""
        if self.phase == "search" and self.quick_target and ordered:
            target_cf = self.quick_target.casefold()
            matches = [p for p in ordered if p.name.casefold() == target_cf]
            if len(matches) == 1:
                matched = matches[0]
                if self._can_auto_send_peer(matched):
                    self.targets = ordered
                    self._auto_sent = True
                    self._send(matched)
                    return
                # Device name matched, but IP differs from last trusted address on shared LAN.
                self.quick_target = ""
                self.switch_manual.hide()
                auto_guard_notice = f"发现「{matched.name}」({matched.host})，地址与上次不同，请核对后点击发送。"
            elif len(matches) > 1:
                self.quick_target = ""
                self.switch_manual.hide()
                auto_guard_notice = f"发现 {len(matches)} 台名为「{matches[0].name}」的设备，请核对地址后选择发送。"
        if ordered and self.targets == ordered and self.devices.widget() is not None:
            if auto_guard_notice:
                self._status(auto_guard_notice)
            return
        self.targets = ordered
        self.alt_net_btn.hide()
        area = QWidget()
        area.setObjectName("targets")
        rows = QVBoxLayout(area)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        first_button = None
        for peer in ordered:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 4, 0)
            row.setSpacing(12)
            row.addWidget(self._icon("phone", "accent", 26))
            labels = QVBoxLayout()
            labels.setSpacing(2)
            name_row = QHBoxLayout()
            name_row.setContentsMargins(0, 0, 0, 0)
            name_row.setSpacing(6)
            name = _label(style="strong")
            is_pref = bool(
                self._preferred_device
                and peer.name.casefold() == self._preferred_device.casefold()
                and (not self._preferred_device_host or peer.host == self._preferred_device_host)
            )
            _ellipsize(name, peer.name, 190 if is_pref else 230)
            name_row.addWidget(name)
            if is_pref:
                badge = _label("常用", "preferredBadge")
                name_row.addWidget(badge)
            name_row.addStretch(1)
            labels.addLayout(name_row)
            labels.addWidget(_label(peer.host, "minor"))
            row.addLayout(labels, 1)
            button = _button("发送", lambda checked=False, p=peer: self._send(p), "settingsBtnPrimary")
            button.setAccessibleName(f"发送到 {peer.name}，{peer.host}")
            button.setIcon(control_icon("send", self.colors["accent_text"]))
            if first_button is None:
                first_button = button
            row.addWidget(button)
            rows.addLayout(row)
        area.setMinimumHeight(64 * len(ordered))
        self.devices.setWidget(area)
        self.devices.setFixedHeight(64 * min(3, len(ordered)))
        self.devices.setVisible(bool(ordered))
        if first_button is not None and not self.quick_target:
            first_button.setFocus()
        if auto_guard_notice:
            self._status(auto_guard_notice)
        elif ordered:
            if self.quick_target:
                self._status(f"正在等待「{self.quick_target}」，也可直接点上方设备发送。")
            else:
                self._status("")
        else:
            self._status(
                f"正在连接「{self.quick_target}」并自动发送…" if self.quick_target else "正在搜索设备…"
            )
        self._resize()

    def _resize(self):
        center = self.geometry().center()
        self.card.layout().activate()
        self.adjustSize()
        if self.isVisible():
            screen = self.screen() or QGuiApplication.primaryScreen()
            if screen is None:
                return
            bounds = screen.availableGeometry()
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
        self.alt_net_btn.hide()
        home = phase == "idle"
        self.footer.setVisible(not home)
        latest = self._latest_clipboard_item() if home else None
        if latest is not None:
            self.send_latest.setText(f"发最新：{_item_brief(latest)}")
            target_tip = f"一键发给 {self._preferred_device}" if self._preferred_device else "发送最近一条剪贴板记录"
            self.send_latest.setToolTip(target_tip)
            self.send_latest.show()
            self.confirm_note.hide()
        else:
            self.send_latest.hide()
            self.confirm_note.setVisible(home)
        if phase == "saved" and self.saved is not None and self.offer_files:
            self.copy_saved.setText(self._copy_saved_label())
            self.copy_saved.setIcon(control_icon("clipboard", self.colors["accent"]))
            self.copy_saved.setToolTip("复制到剪贴板，可直接 Ctrl+V 粘贴")
            self.copy_saved.show()
        else:
            self.copy_saved.hide()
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
        self.switch_manual.setVisible(phase == "search" and bool(self.quick_target))
        self.devices.hide()
        self.buttons.setVisible(bool(primary or secondary or pick or self.send_latest.isVisible() or self.copy_saved.isVisible()))
        for btn, text in ((self.action, primary), (self.cancel, secondary), (self.pick, pick)):
            btn.setVisible(bool(text))
            btn.setText(text)
        self.options.setEnabled(phase not in ("sending", "confirm", "receiving"))
        self._tick()
        self._resize()

    def _find_alt_network(self):
        for net in self._available_networks:
            if net == self.network:
                continue
            if net.address == "192.168.137.1":
                return net
            if not any(h in net.name.lower() for h in _VIRTUAL_NIC_HINTS):
                return net
        return None

    def _switch_alt_network(self):
        if self._alt_network is not None:
            self._refresh(selected=self._alt_network)

    def _refresh(self, checked=False, *, selected=None):
        # A network change must not leave a receiver active on the old subnet.
        self.load_timer.stop()
        self._auto_close_at = 0.0
        self._auto_close_left = 0
        if selected is not None:
            self.network = selected
            self._remember_share_prefs(network_addr=selected.address)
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
        self._available_networks = available
        if self.network not in available:
            if self._preferred_network_addr:
                self.network = next((n for n in available if n.address == self._preferred_network_addr), None)
            if self.network not in available:
                self.network = available[0] if available else None
        self._alt_network = self._find_alt_network()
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
            self._status("手机暂时无法发现本机，仍可从电脑拖入或选择文件发送。")
        elif self.advertised:
            self._status("手机分享文件时选上方电脑；也可直接把电脑文件拖到此窗口发送。")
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
        self._cancel_auto_close()
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要发送的文件")
        if paths and self.phase not in ("confirm", "receiving"):
            self.items = [ClipboardItem(ClipboardItem.now_utc(), "files", file_paths=tuple(paths))]
            # Manual file picking inside ShareDialog keeps device selection explicit so users
            # can easily send to a different phone without racing auto-send.
            self.quick_target = ""
            self._auto_sent = False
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
        if self.phase == "sent" and self._auto_close_at > 0.0:
            left = math.ceil(self._auto_close_at - time.monotonic())
            if left <= 0:
                self._auto_close_at = 0.0
                self._auto_close_left = 0
                self.reject()
                return
            self._auto_close_left = left
            if self.chosen is not None:
                self.hint.setText(f"{self.chosen.name} 已接收 · {left} 秒后自动关闭")
        if self.phase == "search" and not self.targets and time.monotonic() - self.search_started >= 4:
            self._status("请在手机上打开「小米互传」，设为「所有人可见」。仍找不到手机时，请检查右上角的网络。")
            if self._alt_network is not None and not self.alt_net_btn.isVisible():
                alt_name = "移动热点" if self._alt_network.address == "192.168.137.1" else self._alt_network.name
                self.alt_net_btn.setText(f"切换到「{alt_name}」重试")
                self.alt_net_btn.show()
                self._resize()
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
            self._cancel_auto_close()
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
            search_msg = f"正在连接「{self.quick_target}」并自动发送…" if self.quick_target else "正在搜索设备…"
            self._screen("search", files=value, status=search_msg)
        elif kind == "peers" and self.phase == "search":
            self._show_peers(value)
        elif kind == "status" and (not worker.incoming or self.phase in ("idle", "receiving")):
            self._status(value)
        elif kind == "progress":
            done, total = value
            self.progress.show()
            self.progress.setValue(done * 1000 // max(1, total))
            elapsed = max(0.05, time.monotonic() - self._transfer_started) if self._transfer_started else 0.0
            if elapsed > 0.15 and done > 0:
                self._status(f"{_size(done)} / {_size(total)}  ·  {_size(done / elapsed)}/s")
            else:
                self._status(f"{_size(done)} / {_size(total)}")

    def _send(self, peer):
        if self.phase != "search" or peer not in self.targets or self.pending:
            return
        self.chosen = peer
        self._transfer_started = time.monotonic()
        if "receive" in self.workers:
            self.workers["receive"].stop()
            self.advertised = False
        self._screen("sending", icon="phone", title=peer.name, hint=peer.host,
                     files=self.files, status="正在连接手机…", secondary="取消发送")
        self.workers["send"].answer(peer)

    def _go(self):
        self._cancel_auto_close()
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
            self._transfer_started = time.monotonic()
            self._screen("receiving", title="正在接收", hint="请保持网络连接。", files=self.offer_files,
                         status="等待手机发送…", secondary="取消接收")
            self.workers["receive"].answer(True)

    def _cancel(self):
        self._cancel_auto_close()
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
            self._auto_sent = False
            self._screen("error", title="接收未完成" if incoming else "发送未完成",
                         hint=result, primary="重试", secondary="关闭")
        elif state == "saved":
            self.saved = result
            self.items = []
            self.files = []
            saved_paths: list[str] = []
            for f in self.offer_files:
                candidate = result / f.name
                try:
                    if candidate.is_file():
                        saved_paths.append(str(candidate))
                except OSError:
                    continue
            added_to_history = False
            parent = self.parent()
            if saved_paths and parent is not None and hasattr(parent, "_notify_share_received"):
                added_to_history = bool(parent._notify_share_received(saved_paths))
            saved_hint = (
                "已保存到「下载 / ClipHist 互传」并加入最近记录，双击文件可直接打开。"
                if added_to_history
                else "已保存到「下载 / ClipHist 互传」，双击文件可直接打开。"
            )
            self._screen("saved", icon="success", title="接收完成",
                         hint=saved_hint, files=self.offer_files,
                         primary="打开文件夹", secondary="完成")
        elif state == "sent":
            self.items = []
            self.quick_target = ""
            if self.chosen is not None:
                self._remember_share_prefs(
                    device_name=self.chosen.name,
                    device_host=self.chosen.host,
                    network_addr=self.network.address if self.network else "",
                )
            if self._auto_sent:
                self._auto_close_at = time.monotonic() + 3.0
                self._auto_close_left = 3
                hint_text = f"{self.chosen.name} 已接收 · 3 秒后自动关闭"
            else:
                self._auto_close_at = 0.0
                self._auto_close_left = 0
                hint_text = f"{self.chosen.name} 已接收"
            self._auto_sent = False
            self._screen("sent", icon="success", title="发送成功", hint=hint_text,
                         files=self.files, primary="完成", pick="继续发送")
            self.files = []
        self._listen()
        if self.phase in ("idle", "sent", "saved", "error") and not self.pending:
            self.became_idle.emit()

    def reject(self):
        self._auto_close_at = 0.0
        self._auto_close_left = 0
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
