from __future__ import annotations

import ctypes
import os

from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime
from time import monotonic
from typing import Callable

from PySide6.QtCore import (
    QObject,
    QEvent,
    QEventLoop,
    QItemSelectionModel,
    QMimeData,
    QPoint,
    QRect,
    QRunnable,
    QSignalBlocker,
    QSize,
    QThreadPool,
    QTimer,
    QUrl,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QFont, QFontMetrics, QColor, QCursor, QDrag, QGuiApplication, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QAbstractButton,
    QAbstractItemView,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QStyle,
    QStyledItemDelegate,
    QTabWidget,
    QTabBar,
    QStackedWidget,
    QToolButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .favorites import item_fingerprint
from .image_drag import DragImage, ImageDragStore
from .models import ClipboardItem
from .prompts import Prompt, PromptStore, UNCATEGORIZED
from .ui_icons import app_logo, control_icon, type_icon
from .ui_prompts import CategoryBar, PromptDialog
from .themes import dialog_styles, theme_colors
from .text_util import (
    _RE_RTF_CTRL,
    _RE_WS,
    extract_html_fragment,
    html_to_plain_text,
    rtf_to_plain_text,
    trim_plain_text,
)

ROLE_ITEM = int(Qt.UserRole)
ROLE_FAV_ID = int(Qt.UserRole + 1)
ROLE_IS_FAVORITE = int(Qt.UserRole + 2)
ROLE_TITLE = int(Qt.UserRole + 3)
ROLE_SUBTITLE = int(Qt.UserRole + 4)
ROLE_PROMPT = int(Qt.UserRole + 5)

HISTORY, FAVORITES, PROMPTS = range(3)
TAB_NAMES = ("最近记录", "收藏", "提示词")

MIME_FAV_REORDER = "application/x-cliphist-fav-reorder"

_win_user32 = None


def _get_win_user32():
    global _win_user32
    if _win_user32 is None and os.name == "nt":
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        u.GetWindowThreadProcessId.restype = ctypes.c_uint32
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        _win_user32 = u
    return _win_user32


_HELP_SECTIONS: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "clipboard", "快速上手",
        [
            ("启动", "程序启动后最小化至系统托盘，不占用任务栏。"),
            ("打开面板", "按 Alt+C（默认）或单击托盘图标，面板会在鼠标附近弹出。"),
            ("使用记录", "双击或按 Enter 复制。开启直接粘贴后，内容会粘贴到原窗口。"),
            ("关闭面板", "按 Esc 或点击右上角的关闭按钮，程序会在后台继续记录。"),
        ],
    ),
    (
        "prompt", "提示词",
        [
            ("新建", "按 Ctrl+3 打开提示词页，点击「新建提示词」。也可以选中历史或收藏里的文字，点击「存为提示词」。"),
            ("分类", "编辑时选择分类，或输入新名称。选中分类后可在「管理分类」中改名或删除，提示词会保留。"),
            ("查找与使用", "可搜标题、正文或分类。点击图钉置顶，双击只取正文。"),
            ("编辑", "按 Ctrl+N 新建，F2 编辑，Ctrl+Enter 保存。清空历史不影响提示词。"),
        ],
    ),
    (
        "history", "剪贴板记录",
        [
            ("自动捕获", "复制任意内容（文字、图片、文件、HTML、RTF）后，ClipHist 自动保存至历史顶部。"),
            ("支持类型", "文本 · 链接 · 图片（位图）· 文件路径 · HTML 富文本 · RTF 富文本。"),
            ("自动去重", "连续复制相同内容只保留一条，不会重复叠加。"),
            ("容量上限", "默认保存最近 1000 条，可在设置中调整（最多 10000 条）。"),
            ("暂停监听", "按 Alt+P 或托盘菜单「暂停」，暂停期间复制的内容不会被记录。"),
        ],
    ),
    (
        "search", "搜索与筛选",
        [
            ("关键词搜索", "在顶部搜索框输入文字，列表实时筛选匹配内容（支持文件路径搜索）。"),
            ("聚焦搜索框", "按 Ctrl+F 快速聚焦搜索框并全选已有文字。"),
            ("类型筛选", "点击搜索框旁的「全部类型」，筛选文本、图片、文件、链接或富文本。"),
            ("组合筛选", "类别标签与关键词可同时生效，例如在「图片」类中搜索特定内容。"),
        ],
    ),
    (
        "keyboard", "快捷键一览",
        [
            ("Alt+C", "打开 / 隐藏主面板（可在设置中自定义）。"),
            ("Alt+P", "切换暂停 / 继续监听（可在设置中自定义）。"),
            ("Enter / 双击", "复制记录；启用直接粘贴后会自动粘贴到原窗口。"),
            ("Ctrl+Enter", "始终只复制，不触发直接粘贴。"),
            ("Delete", "删除所选历史或提示词，在收藏页移出所选收藏。"),
            ("Esc", "隐藏面板。"),
            ("Ctrl+F", "聚焦搜索框。"),
            ("Alt+F", "切换收藏状态。在提示词页切换置顶状态。"),
            ("Alt+S", "用小米互传发送所选内容（已记住常用手机时一键直发）。"),
            ("Ctrl+1 / 2 / 3", "分别打开最近记录、收藏、提示词。"),
            ("Tab / Shift+Tab", "前后切换标签页。也可用 Ctrl+Tab，F6 或 Shift+F6 移动控件焦点。"),
            ("空格", "列表获得焦点时，打开 / 关闭选中内容的小窗预览。"),
            ("Ctrl+悬停", "按住 Ctrl 悬停在记录上临时预览，松开即关闭。"),
        ],
    ),
    (
        "star", "收藏功能",
        [
            ("添加收藏", "在「最近记录」列表点击记录右侧星标；也可选中后按 Alt+F 或使用右键菜单。"),
            ("查看收藏", "点击「收藏」标签页，收藏内容持久保存，不受历史上限影响。"),
            ("批量管理", "收藏页支持 Ctrl / Shift 多选；点击「移出收藏」可一次处理多条内容。"),
            ("调整顺序", "在「收藏」列表按住鼠标左键拖动记录，蓝色指示线位置松开即可排序；也可「置顶」或右键「上移 / 下移」。"),
            ("编辑文本", "对文本类收藏右键选择「编辑文本」，可直接修改内容后保存。"),
        ],
    ),
    (
        "eye", "预览功能",
        [
            ("内容预览", "点击「预览」或列表中按空格打开小窗，不占用列表空间；可点击小窗右上角关闭。"),
            ("临时预览", "Ctrl+悬停打开临时小窗，松开 Ctrl 或移开鼠标即关闭；普通悬停不弹出。"),
            ("图片预览", "图片类记录在列表中显示缩略图，预览区显示完整图片并随窗口自动缩放。"),
            ("富文本", "HTML / RTF 内容自动转换为纯文本预览，防止渲染异常。"),
        ],
    ),
    (
        "settings", "设置说明",
        [
            ("打开设置", "点击工具栏右侧齿轮按钮，或托盘右键菜单「设置」。"),
            ("自定义热键", "支持 Ctrl / Alt / Shift / Win 与字母、数字、方向键、F1–F24 的组合。"),
            ("历史条数", "最大保存条数（50–10000），超出后自动淘汰最旧的记录。"),
            ("开机自启", "勾选后在 Windows 启动文件夹创建快捷方式，开机自动运行。"),
            ("窗口大小", "可设置面板初始宽度（400–1600 px）和高度（440–1200 px），保存后立即生效。"),
            ("持久化存储", "托盘菜单「启用持久化」后，历史写入 SQLite 数据库，重启不丢失。"),
        ],
    ),
    (
        "share", "小米互传",
        [
            ("一键发给手机", "悬停记录点击右侧发送图标，或按 Alt+S。首次发送后自动记住常用手机和网络，下次一键直发并自动关闭。"),
            ("文件右键直发", "在设置中开启「资源管理器文件右键菜单」后，可在文件夹里右键选中一个或多个文件，一键发给手机。"),
            ("托盘快捷收发", "右键系统托盘可直接发送最新剪贴板记录、发本地文件，或一键开启接收，无需先打开面板。"),
            ("拖入本地文件", "打开小米互传窗口后，可直接从资源管理器把文件拖进窗口立即发送。"),
            ("收到即用", "手机发来文件后会自动加入「最近记录」方便随时复用或拖出，也可一键复制图片/文字/文件或双击直接打开。"),
        ],
    ),
    (
        "dims", "实用技巧",
        [
            ("拖拽使用", "文本可拖到编辑器；图片可像 PNG 文件一样复制到文件夹或网页上传区，首次拖拽会短暂准备。"),
            ("移动窗口", "拖动面板顶部标题栏可移动窗口；右下角拖动手柄可调整大小。"),
            ("分页浏览", "历史记录过多时，列表底部显示分页控件，可快速跳转到上一页 / 下一页。"),
            ("清空历史", "在更多菜单中选择「清空历史」。收藏和提示词不受影响。"),
            ("数据位置", "配置文件和数据库位于 %APPDATA%\\ClipHist，可手动备份或迁移。"),
        ],
    ),
]


class HelpDialog(QDialog):
    """使用指南对话框。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("使用指南")
        self.setProperty("frameless", True)
        self._colors = theme_colors(getattr(parent, "_theme_mode", "system"))
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setModal(True)
        self._drag_pos: QPoint | None = None

        card = QFrame(self)
        card.setObjectName("helpCard")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(20, 37, 63, 66))
        card.setGraphicsEffect(shadow)

        # ── Title bar ──
        title_bar = QHBoxLayout()
        title_bar.setSpacing(8)

        icon_lbl = QLabel(card)
        icon_lbl.setPixmap(type_icon("help", self._colors["accent"], 20, self.devicePixelRatioF()))
        icon_lbl.setObjectName("helpIcon")
        icon_lbl.setFixedSize(32, 32)
        icon_lbl.setAlignment(Qt.AlignCenter)
        title_bar.addWidget(icon_lbl)

        title_lbl = QLabel("ClipHist 使用指南", card)
        title_lbl.setObjectName("helpTitle")
        title_bar.addWidget(title_lbl)
        title_bar.addStretch(1)

        ver_lbl = QLabel(f"v{__version__}", card)
        ver_lbl.setObjectName("helpVer")
        title_bar.addWidget(ver_lbl)

        btn_close = QToolButton(card)
        btn_close.setObjectName("btnWinControl")
        btn_close.setIcon(control_icon("close", self._colors["muted"]))
        btn_close.setAccessibleName("关闭使用指南")
        btn_close.setFixedSize(28, 28)
        btn_close.clicked.connect(self.accept)
        title_bar.addWidget(btn_close)

        # ── Separator ──
        sep = QFrame(card)
        sep.setFrameShape(QFrame.HLine)
        sep.setObjectName("helpSep")

        # ── Scrollable content ──
        scroll = QScrollArea(card)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setObjectName("helpScroll")

        content = QWidget()
        content.setObjectName("helpContent")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(4, 4, 8, 4)
        content_layout.setSpacing(10)

        for icon, section_title, items in _HELP_SECTIONS:
            content_layout.addWidget(self._build_section(content, icon, section_title, items))

        content_layout.addStretch(1)
        content.setLayout(content_layout)
        scroll.setWidget(content)

        # ── Footer ──
        footer = QLabel(
            "数据目录：<b>%APPDATA%\\ClipHist</b>　·　托盘右键菜单可快速访问所有功能",
            card,
        )
        footer.setObjectName("helpFooter")
        footer.setWordWrap(True)

        body = QVBoxLayout(card)
        body.setContentsMargins(20, 16, 20, 18)
        body.setSpacing(10)
        body.addLayout(title_bar)
        body.addWidget(sep)
        body.addWidget(scroll, 1)
        body.addWidget(footer)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.addWidget(card)

        self.resize(560, 640)
        self._apply_styles()

    def _build_section(self, parent: QWidget, icon: str, title: str, items: list[tuple[str, str]]) -> QFrame:
        frame = QFrame(parent)
        frame.setObjectName("helpSection")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(7)

        header = QHBoxLayout()
        header.setSpacing(7)
        icon_lbl = QLabel(frame)
        icon_lbl.setPixmap(type_icon(icon, self._colors["accent"], 18, self.devicePixelRatioF()))
        title_lbl = QLabel(title, frame)
        title_lbl.setObjectName("helpSectionTitle")
        header.addWidget(icon_lbl)
        header.addWidget(title_lbl)
        header.addStretch(1)
        layout.addLayout(header)

        for term, desc in items:
            row = QHBoxLayout()
            row.setSpacing(10)
            row.setContentsMargins(4, 0, 0, 0)
            term_lbl = QLabel(term, frame)
            term_lbl.setObjectName("helpTerm")
            term_lbl.setFixedWidth(112)
            term_lbl.setAlignment(Qt.AlignRight | Qt.AlignTop)
            term_lbl.setWordWrap(False)
            desc_lbl = QLabel(desc, frame)
            desc_lbl.setObjectName("helpDesc")
            desc_lbl.setWordWrap(True)
            row.addWidget(term_lbl)
            row.addWidget(desc_lbl, 1)
            layout.addLayout(row)

        return frame

    def _apply_styles(self) -> None:
        mode = getattr(self.parentWidget(), "_theme_mode", "system")
        self.setStyleSheet(dialog_styles(mode))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        parent = self.parentWidget()
        if parent is not None and parent.isVisible():
            area = (parent.screen() or QGuiApplication.primaryScreen()).availableGeometry()
            cx = parent.x() + (parent.width() - self.width()) // 2
            cy = parent.y() + (parent.height() - self.height()) // 2
        else:
            area = (QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()).availableGeometry()
            cx = area.left() + (area.width() - self.width()) // 2
            cy = area.top() + (area.height() - self.height()) // 2
        cx = max(area.left(), min(cx, area.right() - self.width() + 1))
        cy = max(area.top(), min(cy, area.bottom() - self.height() + 1))
        self.move(cx, cy)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and int(event.position().y()) <= 52:
            self._drag_pos = QPoint(int(event.globalPosition().x()), int(event.globalPosition().y()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            cur = QPoint(int(event.globalPosition().x()), int(event.globalPosition().y()))
            self.move(self.pos() + cur - self._drag_pos)
            self._drag_pos = cur
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = None
        super().mouseReleaseEvent(event)


class _ClipListWidget(QListWidget):
    file_copied_outside = Signal()
    drag_status = Signal(str)

    def __init__(self, get_item: Callable[[int], ClipboardItem | None], parent: QWidget | None = None,
                 load_blobs: Callable[[ClipboardItem], ClipboardItem] | None = None,
                 on_reorder: Callable[[str, str, bool], None] | None = None,
                 image_drag_store: ImageDragStore | None = None,
                 can_reorder: Callable[[], bool] | None = None) -> None:
        super().__init__(parent)
        self._get_item = get_item
        self._load_blobs = load_blobs
        self._on_reorder = on_reorder
        self._can_reorder = can_reorder
        self.trim_text_edges = False
        self._image_drag_store = image_drag_store or ImageDragStore(self)
        self._pending_drag: tuple[ClipboardItem, ClipboardItem] | None = None
        self._drag_retry = QTimer(self)
        self._drag_retry.setInterval(40)
        self._drag_retry.timeout.connect(self._check_image_drag)
        self._image_drag_store.ready.connect(lambda _key: self._check_image_drag())
        self._drag_wait_loop: QEventLoop | None = None
        self._drag_starting = False
        self._drag_result: DragImage | None = None
        self._drag_error = ""
        self._drag_deadline = 0.0
        self._drop_line: QWidget | None = None
        self.setAttribute(Qt.WA_InputMethodEnabled, True)
        self.setDragEnabled(True)
        if on_reorder is not None:
            self.setAcceptDrops(True)

    def inputMethodQuery(self, query):  # type: ignore[override]
        if query == Qt.ImEnabled:
            return True
        return super().inputMethodQuery(query)

    def _reorder_allowed(self) -> bool:
        return self._on_reorder is not None and (self._can_reorder is None or self._can_reorder())

    def _reorder_id_at(self, row: int) -> str | None:
        item = self.item(row)
        if item is None:
            return None
        fav_id = item.data(ROLE_FAV_ID)
        return fav_id if isinstance(fav_id, str) else None

    def _reorder_anchor_at(self, pos: QPoint) -> tuple[str, bool, int] | None:
        """Return (anchor fav id, insert after anchor, indicator y) for a drop at pos."""
        item = self.itemAt(pos)
        if item is None:
            first = self.item(0)
            last = self.item(self.count() - 1)
            if first is None or last is None:
                return None
            first_rect = self.visualItemRect(first)
            if pos.y() < first_rect.top():
                item, after, y = first, False, first_rect.top()
            else:
                last_rect = self.visualItemRect(last)
                item, after, y = last, True, last_rect.bottom() + 1
        else:
            rect = self.visualItemRect(item)
            after = pos.y() >= rect.top() + rect.height() / 2
            y = rect.bottom() + 1 if after else rect.top()
        fav_id = item.data(ROLE_FAV_ID)
        if not isinstance(fav_id, str):
            return None
        return fav_id, after, y

    def _show_drop_line(self, y: int) -> None:
        if self._drop_line is None:
            line = QWidget(self.viewport())
            line.setAttribute(Qt.WA_TransparentForMouseEvents)
            line.setFixedHeight(2)
            line.setStyleSheet(f"background: {self.palette().highlight().color().name()};")
            self._drop_line = line
        self._drop_line.setGeometry(0, max(0, y - 1), self.viewport().width(), 2)
        self._drop_line.show()
        self._drop_line.raise_()

    def _hide_drop_line(self) -> None:
        if self._drop_line is not None:
            self._drop_line.hide()

    def _start_reorder_drag(self, reorder_id: str | None) -> None:
        """Fallback drag carrying only the reorder marker when no payload can be built."""
        if reorder_id is None:
            return
        mime = QMimeData()
        mime.setData(MIME_FAV_REORDER, reorder_id.encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.MoveAction | Qt.CopyAction)

    def cancel_pending_drag(self) -> None:
        self._pending_drag = None
        self._drag_result = None
        self._drag_retry.stop()
        if self._drag_wait_loop is not None:
            self._drag_wait_loop.quit()
        self.drag_status.emit("")

    def _check_image_drag(self) -> None:
        if self._pending_drag is None:
            return
        source, image = self._pending_drag
        current = self._get_item(self.currentRow())
        same_source = current is source or (
            current is not None and current._fingerprint and current._fingerprint == source._fingerprint
        )
        if not (QApplication.mouseButtons() & Qt.LeftButton) or not same_source:
            self.cancel_pending_drag()
            return
        if monotonic() >= self._drag_deadline:
            self._drag_error = "图片准备较慢，请稍后重新拖拽"
        else:
            try:
                loaded = self._load_blobs(image) if image.needs_blob_load and self._load_blobs else image
                if loaded is None or loaded.needs_blob_load:
                    return
                self._drag_result = self._image_drag_store.request(loaded, _qimage_from_dib)
            except (ValueError, OSError):
                self._drag_error = "图片准备失败，请重新拖拽"
        if self._drag_result is not None or self._drag_error:
            if self._drag_wait_loop is not None:
                self._drag_wait_loop.quit()

    def _wait_for_image(self, source: ClipboardItem, image: ClipboardItem, status: str) -> DragImage | None:
        self._pending_drag = (source, image)
        self._drag_result = None
        self._drag_error = ""
        self._drag_deadline = monotonic() + 10
        loop = QEventLoop(self)
        self._drag_wait_loop = loop
        old_cursor = self.viewport().cursor()
        try:
            self._check_image_drag()
            if self._pending_drag is not None and self._drag_result is None and not self._drag_error:
                self.drag_status.emit(status)
                self.viewport().setCursor(Qt.BusyCursor)
                self._drag_retry.start()
                # Keep this mouse gesture alive until exec(); worker completion,
                # release, Escape and paint events still run in this local loop.
                loop.exec()
            return self._drag_result
        finally:
            self._drag_retry.stop()
            self._drag_wait_loop = None
            self._pending_drag = None
            self.viewport().setCursor(old_cursor)
            loop.deleteLater()

    def mouseMoveEvent(self, event):
        if self._drag_wait_loop is not None:
            event.accept()
            return
        super().mouseMoveEvent(event)

    def startDrag(self, supportedActions):  # type: ignore[override]
        if self._drag_starting:
            return
        self._drag_starting = True
        self._drag_error = ""
        try:
            self._execute_drag(supportedActions)
        finally:
            self.cancel_pending_drag()
            self._drag_starting = False
            if self._drag_error:
                self.drag_status.emit(self._drag_error)

    def _execute_drag(self, supportedActions):
        row = self.currentRow()
        it = self._get_item(row)
        if it is None:
            return
        reorder_id = self._reorder_id_at(row)

        mime = QMimeData()
        preview = None
        copy_only = it.item_type in ("files", "image")
        if copy_only:
            payload = self._file_drag_payload(it)
            if payload is None:
                return
            urls, preview = payload
            if not urls:
                self._start_reorder_drag(reorder_id)
                return
            mime.setUrls(urls)
            if preview is not None:
                mime.setImageData(preview.image)
        elif it.item_type in ("text", "html", "rtf"):
            text = it.text or ""
            if self.trim_text_edges and it.item_type == "text":
                text = trim_plain_text(text)
            mime.setText(text)
        else:
            self._start_reorder_drag(reorder_id)
            return

        if reorder_id is not None:
            mime.setData(MIME_FAV_REORDER, reorder_id.encode("utf-8"))
        self.drag_status.emit("")
        drag = QDrag(self)
        drag.setMimeData(mime)
        if preview is not None:
            drag.setPixmap(QPixmap.fromImage(preview.thumbnail))
        # File drags should always behave like copy to avoid moving source files.
        if copy_only:
            action = drag.exec(Qt.CopyAction)
            if action == Qt.CopyAction and drag.target() is None:
                self.file_copied_outside.emit()
        else:
            drag.exec(supportedActions)

    def _file_drag_payload(self, source: ClipboardItem) -> tuple[list[QUrl], DragImage | None] | None:
        current = self.currentItem()
        if current is not None and current.isSelected():
            rows = sorted(self.row(row_item) for row_item in self.selectedItems())
            selection = [self._get_item(row) for row in rows]
        else:
            selection = [source]

        paths = [
            path
            for item in selection if item is not None and item.item_type == "files"
            for path in (item.file_paths or ())
        ]
        images = [item for item in selection if item is not None and item.item_type == "image"]
        image_count = len(images)
        preview = None
        for index, image in enumerate(images, 1):
            status = "正在准备图片…" if image_count == 1 else f"正在准备图片 {index}/{image_count}…"
            prepared = self._wait_for_image(source, image, status)
            if prepared is None:
                return None
            if image_count == 1 and not paths:
                preview = prepared
            paths.append(str(prepared.path))

        urls = [QUrl.fromLocalFile(path) for path in dict.fromkeys(paths)]
        return urls, preview

    def dragEnterEvent(self, event):  # type: ignore[override]
        if self._reorder_allowed() and event.mimeData().hasFormat(MIME_FAV_REORDER):
            if event.possibleActions() & Qt.MoveAction:
                event.setDropAction(Qt.MoveAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):  # type: ignore[override]
        if not self._reorder_allowed() or not event.mimeData().hasFormat(MIME_FAV_REORDER):
            self._hide_drop_line()
            event.ignore()
            return
        pos = event.position().toPoint()
        anchor = self._reorder_anchor_at(pos)
        if anchor is None:
            self._hide_drop_line()
            event.ignore()
            return
        self._show_drop_line(anchor[2])
        if event.possibleActions() & Qt.MoveAction:
            event.setDropAction(Qt.MoveAction)
        event.accept()
        bar = self.verticalScrollBar()
        if pos.y() < 20:
            bar.setValue(bar.value() - 16)
        elif pos.y() > self.viewport().height() - 20:
            bar.setValue(bar.value() + 16)

    def dragLeaveEvent(self, event):  # type: ignore[override]
        self._hide_drop_line()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):  # type: ignore[override]
        self._hide_drop_line()
        if not self._reorder_allowed() or not event.mimeData().hasFormat(MIME_FAV_REORDER):
            event.ignore()
            return
        anchor = self._reorder_anchor_at(event.position().toPoint())
        if anchor is None:
            event.ignore()
            return
        try:
            src_id = bytes(event.mimeData().data(MIME_FAV_REORDER)).decode("utf-8")
        except UnicodeDecodeError:
            event.ignore()
            return
        anchor_id, after, _y = anchor
        if event.possibleActions() & Qt.MoveAction:
            event.setDropAction(Qt.MoveAction)
        event.accept()
        if anchor_id != src_id:
            self._on_reorder(src_id, anchor_id, after)


def _qimage_from_dib(dib: bytes) -> QImage | None:
    if not dib:
        return None
    import struct

    try:
        header_size = struct.unpack_from("<I", dib, 0)[0]
        if header_size < 40:
            return None
        bit_count = struct.unpack_from("<H", dib, 14)[0]
        clr_used = struct.unpack_from("<I", dib, 32)[0]
        if bit_count <= 8:
            palette_entries = clr_used or (1 << bit_count)
        else:
            palette_entries = 0
        offset = 14 + header_size + palette_entries * 4
        file_size = 14 + len(dib)
        bf = b"BM" + struct.pack("<IHHI", file_size, 0, 0, offset)
        bmp_bytes = bf + dib
        img = QImage.fromData(bmp_bytes, "BMP")
        if img is None or img.isNull():
            return None
        return img
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class _ImageDecodeRequest:
    key: tuple
    raw: bytes
    width: int
    height: int
    dpr: float


@dataclass(frozen=True, slots=True)
class _ImageDecodeResult:
    key: tuple
    image: QImage | None
    dpr: float
    error: str | None = None


class _ImageDecodeSignals(QObject):
    finished = Signal(object)


class _ImageDecodeTask(QRunnable):
    """Decode and scale one DIB away from the GUI thread."""

    def __init__(self, request: _ImageDecodeRequest) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.request = request
        self.signals = _ImageDecodeSignals()

    def run(self) -> None:  # type: ignore[override]
        request = self.request
        try:
            image = _qimage_from_dib(request.raw)
            if image is None or image.isNull():
                raise ValueError("图片数据不可用")
            image = image.scaled(
                request.width,
                request.height,
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            if image.isNull():
                raise ValueError("图片缩放失败")
            image.setDevicePixelRatio(request.dpr)
            result = _ImageDecodeResult(request.key, image, request.dpr)
        except Exception as exc:
            result = _ImageDecodeResult(request.key, None, request.dpr, str(exc))
        self.signals.finished.emit(result)


class _ImageDecodeQueue(QObject):
    """Bounded image decode queue whose cache is owned by the UI thread."""

    _MAX_ACTIVE = 2
    _MAX_IN_FLIGHT = 32
    _MAX_IN_FLIGHT_BYTES = 64 * 1024 * 1024
    _MAX_CACHE_ENTRIES = 384
    _MAX_CACHE_BYTES = 48 * 1024 * 1024
    _MAX_FAILED_ENTRIES = 128

    def __init__(
        self,
        on_ready: Callable[[tuple, QPixmap | None], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_ready = on_ready
        self._pool = QThreadPool.globalInstance()
        self._pending: OrderedDict[tuple, _ImageDecodeRequest] = OrderedDict()
        self._active: dict[tuple, _ImageDecodeTask] = {}
        self._inflight_bytes = 0
        self._cache: OrderedDict[tuple, QPixmap] = OrderedDict()
        self._cache_bytes = 0
        self._failed: OrderedDict[tuple, None] = OrderedDict()
        self._closed = False

    @staticmethod
    def make_key(source_key: tuple, kind: str, width: int, height: int, dpr: float) -> tuple:
        return (
            "image",
            kind,
            source_key,
            max(1, int(width)),
            max(1, int(height)),
            round(max(1.0, float(dpr)), 3),
        )

    @staticmethod
    def _pixmap_bytes(pixmap: QPixmap) -> int:
        try:
            value = int(pixmap.sizeInBytes())
            if value > 0:
                return value
        except Exception:
            pass
        return max(1, pixmap.width() * pixmap.height() * 4)

    def request(
        self,
        key: tuple,
        raw: bytes,
        width: int,
        height: int,
        dpr: float,
    ) -> QPixmap | None:
        """Return a cached pixmap or enqueue one without doing image work here."""
        if self._closed or not raw:
            return None

        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        if key in self._failed or key in self._pending or key in self._active:
            return None

        # Keep the submitted work bounded. Old queued rows are less useful than
        # the row the user is looking at now; running tasks are never cancelled.
        raw_size = len(raw)
        if raw_size > self._MAX_IN_FLIGHT_BYTES:
            return None
        while (
            len(self._pending) + len(self._active) >= self._MAX_IN_FLIGHT
            or self._inflight_bytes + raw_size > self._MAX_IN_FLIGHT_BYTES
        ):
            if not self._pending:
                return None
            _, dropped = self._pending.popitem(last=False)
            self._inflight_bytes -= len(dropped.raw)

        self._pending[key] = _ImageDecodeRequest(
            key=key,
            raw=raw,
            width=max(1, int(width * max(1.0, float(dpr)))),
            height=max(1, int(height * max(1.0, float(dpr)))),
            dpr=max(1.0, float(dpr)),
        )
        self._inflight_bytes += raw_size
        self._pump()
        return None

    def cached(self, key: tuple) -> QPixmap | None:
        """Return a decoded image without requiring its source blob."""
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
        return cached

    def _pump(self) -> None:
        if self._closed:
            return
        while len(self._active) < self._MAX_ACTIVE and self._pending:
            key, request = self._pending.popitem(last=False)
            task = _ImageDecodeTask(request)
            task.signals.finished.connect(self._task_finished, Qt.QueuedConnection)
            self._active[key] = task
            try:
                self._pool.start(task)
            except Exception as exc:
                self._active.pop(key, None)
                self._inflight_bytes -= len(request.raw)
                self._failed[key] = None
                self._failed.move_to_end(key)
                self._trim_failed()
                try:
                    self._on_ready(key, None)
                except Exception:
                    pass
                # Continue pumping any remaining queued requests.
                if exc:
                    continue

    def _trim_failed(self) -> None:
        while len(self._failed) > self._MAX_FAILED_ENTRIES:
            self._failed.popitem(last=False)

    def _task_finished(self, result: _ImageDecodeResult) -> None:
        key = result.key
        task = self._active.pop(key, None)
        if task is not None:
            self._inflight_bytes -= len(task.request.raw)
        if self._closed:
            return

        pixmap: QPixmap | None = None
        if result.image is None or result.image.isNull():
            self._failed[key] = None
            self._failed.move_to_end(key)
            self._trim_failed()
        else:
            try:
                # This is deliberately the only QPixmap conversion in the
                # worker pipeline, and this slot always runs in the UI thread.
                pixmap = QPixmap.fromImage(result.image)
                pixmap.setDevicePixelRatio(result.dpr)
                if pixmap.isNull():
                    pixmap = None
            except Exception:
                pixmap = None
            if pixmap is None:
                self._failed[key] = None
                self._failed.move_to_end(key)
                self._trim_failed()
            else:
                previous = self._cache.pop(key, None)
                if previous is not None:
                    self._cache_bytes -= self._pixmap_bytes(previous)
                self._cache[key] = pixmap
                self._cache_bytes += self._pixmap_bytes(pixmap)
                while (
                    len(self._cache) > self._MAX_CACHE_ENTRIES
                    or self._cache_bytes > self._MAX_CACHE_BYTES
                ) and len(self._cache) > 1:
                    _, evicted = self._cache.popitem(last=False)
                    self._cache_bytes -= self._pixmap_bytes(evicted)

        try:
            self._on_ready(key, pixmap)
        except Exception:
            # A panel can be closing while a queued completion is delivered.
            pass
        self._pump()

    def close(self) -> None:
        """Drop queued work and ignore completions from already running tasks."""
        self._closed = True
        self._inflight_bytes -= sum(len(request.raw) for request in self._pending.values())
        self._pending.clear()
        self._on_ready = lambda *_: None

    def reopen(self) -> None:
        self._closed = False


def _html_fragment_from_clipboard(raw: bytes, max_len: int = 12000) -> str | None:
    """Extract the HTML fragment from raw CF_HTML bytes, truncated to *max_len*."""
    if not raw:
        return None
    frag = extract_html_fragment(raw)
    if frag:
        return frag.strip()[:max_len]
    try:
        s = raw.decode("utf-8", errors="ignore").strip()
        return s[:max_len]
    except Exception:
        return None


def _rtf_to_plain(raw: bytes, max_len: int = 12000) -> str:
    return rtf_to_plain_text(raw, max_len=max_len)


def _html_to_plain(s: str, max_len: int = 12000) -> str:
    return html_to_plain_text(s, max_len=max_len)


def _clean_preview(item: ClipboardItem, max_len: int = 120) -> str:
    s = item.preview(10_000)
    if item.item_type == "html":
        s = _html_to_plain(s, max_len=10_000)
    elif item.item_type == "rtf":
        s = _RE_RTF_CTRL.sub(" ", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _RE_WS.sub(" ", s).strip()
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _favorite_title(item: ClipboardItem, max_len: int = 150) -> str:
    """收藏列表中文件项只显示文件名，不显示完整路径。"""
    if item.item_type == "files":
        paths = item.file_paths or ()
        if paths:
            name = os.path.basename(paths[0].rstrip("\\/")) or paths[0]
            if len(paths) > 1:
                name = f"{name} +{len(paths) - 1}"
            return name if len(name) <= max_len else name[: max_len - 1] + "…"
    if item.item_type == "image":
        return "图片"
    return _clean_preview(item, max_len)


def _secondary_text(item: ClipboardItem) -> str:
    kind = _ClipItemDelegate._TYPE_LABELS.get(item.display_type, "内容")
    if item.item_type == "files":
        return f"文件 · {len(item.file_paths or ())} 个文件"
    if item.item_type in ("image", "html", "rtf"):
        size = item.raw_size or len(item.raw_bytes or b"")
        return f"{kind} · {max(1, size // 1024):,} KB" if size else kind
    return f"{kind} · {len(item.text or ''):,} 字"


@dataclass(frozen=True, slots=True)
class _RowModel:
    title: str
    subtitle: str
    item_type: str


class _ClipItemDelegate(QStyledItemDelegate):
    _TYPE_LABELS: dict[str, str] = {
        "text": "文本",
        "files": "文件",
        "image": "图片",
        "html": "HTML",
        "rtf": "RTF",
        "link": "链接",
    }
    _PROMPT_KIND_MAP: dict[str, str] = {
        "写作": "write",
        "编程": "code",
        "办公": "work",
        "翻译": "translate",
        "绘图": "palette",
    }

    def __init__(
        self,
        parent: QWidget | None = None,
        load_blobs: Callable[[ClipboardItem], ClipboardItem] | None = None,
        request_thumbnail: Callable[[ClipboardItem, int, float], QPixmap | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._load_blobs = load_blobs
        self._request_thumbnail = request_thumbnail
        self._preview_cache: dict[tuple, str] = {}
        self._secondary_cache: dict[tuple, str] = {}
        self._stamp_cache: dict[datetime, str] = {}
        self._stamp_today = datetime.now().date()
        self._stamp_day_checked = monotonic()
        self._elide_cache: dict[tuple, str] = {}
        self._font_key: tuple | None = None
        self._fonts: dict[str, tuple[QFont, QFontMetrics]] = {}
        self._colors = theme_colors()
        self._brushes: dict[str, QBrush] = {}
        self._pens: dict[str, QPen] = {}
        self._qcolors: dict[str, QColor] = {}
        self._rebuild_color_cache()

    def clear_caches(self, keep_thumbnails: bool = False) -> None:
        """Clear text caches when items change."""
        self._preview_cache.clear()
        self._secondary_cache.clear()
        self._elide_cache.clear()

    @staticmethod
    def _cache_key(it: ClipboardItem) -> tuple:
        # Key by session-stable record_key and fingerprint so reused DB ids never collide.
        return (it.record_key, it._fingerprint)

    def _cached_preview(self, it: ClipboardItem, max_len: int = 150) -> str:
        key = self._cache_key(it)
        cached = self._preview_cache.get(key)
        if cached is not None:
            return cached
        val = _clean_preview(it, max_len)
        self._preview_cache[key] = val
        if len(self._preview_cache) > 500:
            self._preview_cache.pop(next(iter(self._preview_cache)))
        return val

    def _cached_secondary(self, it: ClipboardItem) -> str:
        key = self._cache_key(it)
        cached = self._secondary_cache.get(key)
        if cached is not None:
            return cached
        val = _secondary_text(it)
        self._secondary_cache[key] = val
        if len(self._secondary_cache) > 500:
            self._secondary_cache.pop(next(iter(self._secondary_cache)))
        return val

    def _rebuild_color_cache(self) -> None:
        colors = self._colors
        self._qcolors = {k: QColor(v) for k, v in colors.items()}
        self._brushes = {k: QBrush(c) for k, c in self._qcolors.items()}
        self._pens = {
            "focus": QPen(self._qcolors["accent"], 1.5),
            "outline": QPen(self._qcolors["outline"], 1),
            "text": QPen(self._qcolors["text"]),
            "muted": QPen(self._qcolors["muted"]),
            "accent": QPen(self._qcolors["accent"]),
        }

    def set_colors(self, colors: dict[str, str]) -> None:
        self._colors = colors
        self._rebuild_color_cache()

    def _ensure_fonts(self, base: QFont) -> dict[str, tuple[QFont, QFontMetrics]]:
        key = (base.family(), base.pointSizeF(), base.pixelSize())
        if key == self._font_key and self._fonts:
            return self._fonts
        self._font_key = key
        self._elide_cache.clear()

        def make(px: int, weight: QFont.Weight) -> tuple[QFont, QFontMetrics]:
            f = QFont(base)
            f.setPixelSize(px)
            f.setWeight(weight)
            return f, QFontMetrics(f)

        self._fonts = {
            "meta": make(12, QFont.Weight.Normal),
            "title": make(14, QFont.Weight.Medium),
            "prompt_title": make(15, QFont.Weight.DemiBold),
            "sub": make(12, QFont.Weight.Normal),
            "prompt_sub": make(13, QFont.Weight.Normal),
        }
        return self._fonts

    def _cached_stamp(self, created_at: datetime) -> str:
        now_m = monotonic()
        if now_m - self._stamp_day_checked >= 30.0:
            self._stamp_day_checked = now_m
            today = datetime.now().date()
            if today != self._stamp_today:
                self._stamp_today = today
                self._stamp_cache.clear()
        cached = self._stamp_cache.get(created_at)
        if cached is not None:
            return cached
        local = created_at.astimezone()
        stamp = local.strftime("%H:%M" if local.date() == self._stamp_today else "%m-%d")
        if len(self._stamp_cache) > 600:
            self._stamp_cache.clear()
        self._stamp_cache[created_at] = stamp
        return stamp

    def _elided(self, slot: str, text: str, width: int, fm: QFontMetrics) -> str:
        if width <= 0 or not text:
            return ""
        key = (slot, width, text)
        cached = self._elide_cache.get(key)
        if cached is not None:
            return cached
        val = fm.elidedText(text, Qt.ElideRight, width)
        if len(self._elide_cache) > 800:
            self._elide_cache.clear()
        self._elide_cache[key] = val
        return val

    def paint(self, painter: QPainter, option, index):  # type: ignore[override]
        it: ClipboardItem | None = index.data(ROLE_ITEM)
        if it is None:
            super().paint(painter, option, index)
            return
        painter.save()
        rect = option.rect
        colors = self._colors
        brushes = self._brushes
        pens = self._pens
        state = option.state
        selected = bool(state & QStyle.State_Selected)
        hovered = bool(state & QStyle.State_MouseOver)
        focused = bool(state & QStyle.State_HasFocus)
        prompt: Prompt | None = index.data(ROLE_PROMPT)
        parent = self.parent()
        dpr = parent.devicePixelRatioF() if parent is not None else 1.0
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        if selected or hovered or focused:
            if focused:
                painter.setPen(pens["focus"])
            elif selected:
                painter.setPen(pens["outline"])
            painter.setBrush(brushes["selection" if selected else "hover"])
            painter.drawRoundedRect(rect.adjusted(1, 2, -2, -3), 10, 10)
            painter.setPen(Qt.NoPen)
        mid = rect.center().y()
        if selected:
            painter.setBrush(brushes["accent"])
            painter.drawRoundedRect(QRect(rect.left() + 2, mid - 12, 3, 26), 1.5, 1.5)

        tile = QRect(rect.left() + 14, mid - 17, 36, 36)
        thumb = self._image_thumb(it, 36, dpr) if it.item_type == "image" else None
        if thumb is not None:
            clip = QPainterPath()
            clip.addRoundedRect(tile, 8, 8)
            painter.setClipPath(clip)
            tdpr = thumb.devicePixelRatio()
            tw, th = thumb.width() / tdpr, thumb.height() / tdpr
            painter.drawPixmap(QPoint(int(tile.center().x() - tw / 2), int(tile.center().y() - th / 2)), thumb)
            painter.setClipping(False)
        else:
            kind = self._PROMPT_KIND_MAP.get(prompt.category, "prompt") if prompt else it.display_type
            painter.setBrush(brushes["key" if selected else "tile"])
            painter.drawRoundedRect(tile, 9, 9)
            icon = type_icon(kind, colors["accent" if selected else "icon"], 20, dpr)
            painter.drawPixmap(tile.topLeft() + QPoint(8, 8), icon)

        left = tile.right() + 13
        show_inline_send = hovered or selected
        right = rect.right() - (76 if show_inline_send else 46)
        width = max(0, right - left)
        fonts = self._ensure_fonts(option.font)
        meta_font, meta_fm = fonts["meta"]
        painter.setFont(meta_font)
        if prompt:
            cat_limit = min(108, width // 3)
            category = self._elided("cat", prompt.category, cat_limit, meta_fm)
            meta_width = meta_fm.horizontalAdvance(category) + 14
            tag = QRect(right - meta_width, mid - 10, meta_width, 22)
            painter.setPen(Qt.NoPen)
            painter.setBrush(brushes["key" if selected else "surface_alt"])
            painter.drawRoundedRect(tag, 5, 5)
            painter.setPen(pens["accent" if selected else "muted"])
            painter.drawText(tag, Qt.AlignCenter, category)
        else:
            painter.setPen(pens["muted"])
            stamp = self._cached_stamp(it.created_at)
            meta_width = 42
            painter.drawText(QRect(right - meta_width, mid - 10, meta_width, 22), Qt.AlignRight | Qt.AlignVCenter, stamp)

        available = max(0, width - meta_width - 12)
        title = index.data(ROLE_TITLE)
        if not title:
            title = self._cached_preview(it, 150)
        title_key = "prompt_title" if prompt else "title"
        title_font, title_fm = fonts[title_key]
        painter.setFont(title_font)
        painter.setPen(pens["text"])
        flags = Qt.AlignLeft | Qt.AlignVCenter
        painter.drawText(QRect(left, mid - 22, available, 22), flags, self._elided(title_key, title, available, title_fm))

        sub_key = "prompt_sub" if prompt else "sub"
        sub_font, sub_fm = fonts[sub_key]
        painter.setFont(sub_font)
        painter.setPen(pens["muted"])
        subtitle = index.data(ROLE_SUBTITLE)
        if not subtitle:
            subtitle = self._cached_secondary(it)
        painter.drawText(QRect(left, mid + 3, available, 19), flags, self._elided(sub_key, subtitle, available, sub_fm))

        if show_inline_send:
            send_pill = QRect(rect.right() - 70, mid - 13, 26, 26)
            painter.setPen(Qt.NoPen)
            painter.setBrush(brushes["key" if selected else "tile"])
            painter.drawRoundedRect(send_pill, 7, 7)
            send_icon = type_icon("send", colors["accent"], 15, dpr)
            painter.drawPixmap(QPoint(rect.right() - 64, mid - 7), send_icon)

        marked = prompt.pinned if prompt else bool(index.data(ROLE_IS_FAVORITE))
        ink = ("accent" if prompt else "star") if marked else "muted"
        mark = type_icon("pin" if prompt else "star", colors[ink], 18, dpr, marked)
        painter.drawPixmap(QPoint(rect.right() - 31, mid - 8), mark)
        painter.restore()

    def sizeHint(self, option, index):  # type: ignore[override]
        return QSize(80, 64 if index.data(ROLE_PROMPT) else 68)

    def _image_thumb(self, it: ClipboardItem, size: int, dpr: float = 1.0) -> QPixmap | None:
        if self._request_thumbnail is None:
            return None
        if dpr < 1.0:
            dpr = 1.0
        # Paint must stay allocation and decode free.  The panel callback only
        # enqueues work and returns a cached pixmap when one is already ready.
        return self._request_thumbnail(it, size, dpr)

class ClipPanel(QWidget):
    _PAGE_SIZE = 100

    def __init__(
        self,
        on_activate: Callable[[ClipboardItem, bool | None], bool | None],
        on_clear: Callable[[], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
        get_favorites: Callable[[], list[tuple[str, ClipboardItem]]] | None = None,
        toggle_favorite: Callable[[ClipboardItem], tuple[bool, str | None]] | None = None,
        remove_favorite: Callable[[str], tuple[bool, str | None]] | None = None,
        remove_favorites: Callable[[list[str]], tuple[bool, str | None]] | None = None,
        reorder_favorites: Callable[[list[str]], tuple[bool, str | None]] | None = None,
        edit_item: Callable[[ClipboardItem, ClipboardItem, bool], tuple[bool, str | None]] | None = None,
        delete_items: Callable[[list[ClipboardItem]], tuple[bool, str | None]] | None = None,
        load_blobs: Callable[[ClipboardItem], ClipboardItem] | None = None,
        on_toggle_pause: Callable[[], None] | None = None,
        on_resize: Callable[[int, int], None] | None = None,
        blob_load_failed: Callable[[ClipboardItem], bool] | None = None,
        prompt_store: PromptStore | None = None,
        theme: str = "system",
        share_device_name: str = "",
        share_device_host: str = "",
        share_network_address: str = "",
        on_share_prefs_changed: Callable[..., None] | None = None,
        get_latest_clipboard_item: Callable[[], ClipboardItem | None] | None = None,
        on_share_received: Callable[[list[str]], bool | None] | None = None,
    ) -> None:
        super().__init__()
        self._on_toggle_pause = on_toggle_pause
        self._on_resize = on_resize
        self._share_device_name = (share_device_name or "").strip()
        self._share_device_host = (share_device_host or "").strip()
        self._share_network_address = (share_network_address or "").strip()
        self._on_share_prefs_changed = on_share_prefs_changed
        self._get_latest_clipboard_item = get_latest_clipboard_item
        self._on_share_received = on_share_received
        self._hover_zone: str = ""
        self._pressed_inline_send: tuple[QListWidget, int] | None = None
        self._programmatic_resize = False
        self._theme_mode = theme
        self._applied_palette: dict[str, str] | None = None
        self._my_pid = os.getpid()
        self._auto_paste = False
        self._ignore_star_release = False
        self._last_filter = ("", "all")
        self._data_version = 0
        self._last_filter_version = -1
        self._fav_id_set: set[str] = set()
        self._live_keys_dirty = False
        self._prewarmed_grab = False
        self._last_tab_label_state: tuple | None = None
        self._last_paused_styled: bool | None = None
        self._last_active_tab_styled: int | None = None
        self._rendered_pages: list[list[tuple]] = [[], [], []]
        self._on_activate = on_activate
        self._on_clear = on_clear
        self._on_open_settings = on_open_settings
        self._get_favorites = get_favorites
        self._toggle_favorite = toggle_favorite
        self._remove_favorite = remove_favorite
        self._remove_favorites = remove_favorites
        self._reorder_favorites = reorder_favorites
        self._edit_item = edit_item
        self._delete_items = delete_items
        self._load_blobs = load_blobs
        self._blob_load_failed = blob_load_failed or (lambda _item: False)
        self._all_items: list[ClipboardItem] = []
        self._filtered_items: list[ClipboardItem] = []
        self._favorites: list[tuple[str, ClipboardItem]] = []
        self._fav_filtered: list[tuple[str, ClipboardItem]] = []
        self._prompts = prompt_store if prompt_store is not None else PromptStore()
        self._prompt_filtered: list[Prompt] = []
        self._live_keys: set[tuple] = set()
        self._row_text_cache: dict[tuple, tuple[str, str]] = {}
        self._search_cache: dict[tuple, str] = {}
        self._pages = [0, 0, 0]
        self._last_clipboard_tab = HISTORY
        self._paused = False
        self._drag_pos: QPoint | None = None
        self._preview_open = False
        self._preview_hover = False
        self._active_category: str = "all"  # "all", "text", "image", "files", "link", "html", "rtf"
        self._panel_closed = False
        self._share_dialog = None
        self._was_active: bool = False
        self._keep_open_after_favorite_drop = False
        self._last_auto_hide_monotonic: float = 0.0
        self._shown_monotonic: float = 0.0
        self._prev_mouse_down: bool = False
        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.setInterval(0)
        self._auto_hide_timer.timeout.connect(self._auto_hide_if_inactive)
        self._focus_watch_timer = QTimer(self)
        self._focus_watch_timer.setInterval(50)
        self._focus_watch_timer.timeout.connect(self._poll_external_focus)
        self._visual_blob_pending: set[tuple] = set()
        self._visual_blob_waiting: set[tuple] = set()
        self._visual_blob_cache: OrderedDict[tuple, ClipboardItem] = OrderedDict()
        self._visual_blob_cache_bytes = 0
        self._visual_blob_cache_limit = 16 * 1024 * 1024
        self._image_decode = _ImageDecodeQueue(self._on_image_decode_ready, self)
        self._image_drag_store = ImageDragStore(self)
        self._popup_image_data: QPixmap | None = None
        self._popup_image_key: tuple | None = None
        self._popup_item: ClipboardItem | None = None

        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        card = QFrame(self)
        card.setObjectName("card")
        self._card = card

        self._search = QLineEdit(card)
        self._search.setPlaceholderText("搜索复制过的内容…")
        self._search.setAccessibleName("搜索剪贴板历史")
        self._search.setMinimumHeight(42)
        self._search.setMinimumWidth(80)
        self._search_icon = QLabel(self._search)
        self._search_icon.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._search_icon.setFixedSize(20, 20)
        self._search_icon.move(12, 11)
        self._search.setTextMargins(26, 0, 0, 0)
        self._search_key = QLabel("Ctrl  F", self._search)
        self._search_key.setObjectName("searchKey")
        self._search_key.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._search_key.setAlignment(Qt.AlignCenter)
        self._search_key.setFixedSize(50, 23)
        self._search.setToolTip("输入关键词搜索；Ctrl+F 聚焦搜索")
        self._search.installEventFilter(self)
        self._search.setClearButtonEnabled(True)

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(40)  # Coalesce typing without a noticeable search delay.
        self._filter_timer.timeout.connect(self._apply_filter)
        self._search.textChanged.connect(lambda: self._filter_timer.start())
        self._search.textChanged.connect(self._sync_search_key)

        # Each tab shares search and activation. Only the prompt tab shows categories.
        self._tabs = QTabWidget(card)
        self._tabs.setObjectName("tabs")
        self._tabs.setMinimumHeight(64)
        self._navigation = QTabBar(card)
        self._navigation.setObjectName("navigation")
        self._navigation.setExpanding(False)
        self._navigation.setFocusPolicy(Qt.TabFocus)
        self._navigation.setDrawBase(False)
        self._navigation.setIconSize(QSize(17, 17))
        self._navigation.setAccessibleName("内容分组")
        self._count_labels = []
        for index, title in enumerate(TAB_NAMES):
            self._navigation.addTab(title)
            count = QLabel(self._navigation)
            count.setObjectName("tabCount")
            count.setAlignment(Qt.AlignCenter)
            count.setAttribute(Qt.WA_TransparentForMouseEvents)
            count.hide()
            self._count_labels.append(count)
        self._navigation.currentChanged.connect(self._tabs.setCurrentIndex)
        self._tabs.currentChanged.connect(self._navigation.setCurrentIndex)

        self._btn_more_types = QToolButton(card)
        self._btn_more_types.setObjectName("btnCategoryChip")
        self._btn_more_types.setText("全部类型")
        self._btn_more_types.setCheckable(True)
        self._btn_more_types.setFixedHeight(42)
        self._btn_more_types.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._btn_more_types.setIconSize(QSize(17, 17))
        self._btn_more_types.setToolTip("筛选记录类型")
        self._btn_more_types.setPopupMode(QToolButton.InstantPopup)
        type_menu = QMenu(self._btn_more_types)
        self._type_actions = {}
        self._type_labels = {"all": "全部类型", "text": "文本", "image": "图片", "files": "文件", "link": "链接", "html": "HTML", "rtf": "RTF"}
        for key, label in self._type_labels.items():
            action = type_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(key == "all")
            action.triggered.connect(lambda checked, k=key: self._set_category(k))
            self._type_actions[key] = action
        self._btn_more_types.setMenu(type_menu)

        self._btn_new_prompt = QPushButton("新建提示词", card)
        self._btn_new_prompt.setObjectName("newPrompt")
        self._btn_new_prompt.setFixedHeight(42)
        self._btn_new_prompt.setToolTip("新建提示词  Ctrl+N")
        self._btn_new_prompt.clicked.connect(lambda: self._open_prompt())
        self._btn_new_prompt.setEnabled(not self._prompts.error)
        self._categories = CategoryBar(self._prompts, card)
        self._categories.changed.connect(self._on_prompt_category_changed)
        self._categories.dialog_closed.connect(self._resume_after_dialog)
        self._categories.manage.setEnabled(not self._prompts.error)

        self._list_all = _ClipListWidget(self._get_filtered_item, card, load_blobs=self._load_blobs,
                                         image_drag_store=self._image_drag_store)
        self._list_fav = _ClipListWidget(
            self._get_fav_filtered_item, card, load_blobs=self._load_blobs,
            on_reorder=self._on_fav_reorder_drop if self._reorder_favorites is not None else None,
            image_drag_store=self._image_drag_store, can_reorder=self._can_reorder_favorites,
        )
        self._list_prompts = _ClipListWidget(
            lambda row: self._list_prompts.item(row).data(ROLE_ITEM) if self._list_prompts.item(row) else None,
            card, image_drag_store=self._image_drag_store,
        )
        self._lists = (self._list_all, self._list_fav, self._list_prompts)
        for index, widget in enumerate(self._lists):
            widget.setAccessibleName(TAB_NAMES[index])
            widget.setUniformItemSizes(True)
            widget.setSelectionMode(QAbstractItemView.SingleSelection if index == PROMPTS else QAbstractItemView.ExtendedSelection)
            widget.setItemDelegate(_ClipItemDelegate(widget, request_thumbnail=self._request_thumbnail))
            widget.setVerticalScrollMode(QListWidget.ScrollPerPixel)
            widget.verticalScrollBar().setSingleStep(18)
            widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            widget.itemActivated.connect(lambda _: self._activate_current())
            widget.setMouseTracking(True)
            widget.currentItemChanged.connect(lambda *_: self._update_preview())
            widget.currentItemChanged.connect(lambda *_: self._sync_tooltips())
            widget.itemSelectionChanged.connect(self._sync_tooltips)
            widget.installEventFilter(self)
            widget.viewport().installEventFilter(self)
            widget.setContextMenuPolicy(Qt.CustomContextMenu)
            widget.customContextMenuRequested.connect(lambda pos, w=widget: self._show_context_menu(w, pos))
            self._tabs.addTab(widget, TAB_NAMES[index])
        self._list_fav.file_copied_outside.connect(self._on_favorite_file_copied)
        self._tabs.tabBar().hide()

        pager = QHBoxLayout()
        pager.setContentsMargins(0, 0, 0, 0)
        pager.addStretch(1)

        self._btn_prev_page = QToolButton(card)
        self._btn_prev_page.setObjectName("btnIcon")
        self._btn_prev_page.setAccessibleName("上一页")
        self._btn_prev_page.setToolTip("上一页")
        self._btn_prev_page.setFixedSize(28, 28)
        self._btn_prev_page.clicked.connect(lambda: self._change_page(-1))
        pager.addWidget(self._btn_prev_page)

        self._page_label = QLabel("第 0/0 页", card)
        self._page_label.setObjectName("pageLabel")
        pager.addWidget(self._page_label)

        self._btn_next_page = QToolButton(card)
        self._btn_next_page.setObjectName("btnIcon")
        self._btn_next_page.setAccessibleName("下一页")
        self._btn_next_page.setToolTip("下一页")
        self._btn_next_page.setFixedSize(28, 28)
        self._btn_next_page.clicked.connect(lambda: self._change_page(1))
        pager.addWidget(self._btn_next_page)

        self._preview_popup = QFrame(self, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self._preview_popup.setObjectName("previewPopup")
        self._preview_popup.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._preview_popup.setAttribute(Qt.WA_TranslucentBackground, False)
        self._preview_popup.hide()
        self._popup_title = QLabel("预览", self._preview_popup)
        self._popup_title.setTextFormat(Qt.PlainText)
        self._popup_title.setObjectName("previewTitle")
        self._popup_meta = QLabel("", self._preview_popup)
        self._popup_meta.setObjectName("previewMeta")
        popup_header = QHBoxLayout()
        popup_header.addWidget(self._popup_title)
        popup_header.addStretch(1)
        popup_header.addWidget(self._popup_meta)
        self._popup_close = QToolButton(self._preview_popup)
        self._popup_close.setObjectName("btnWinClose")
        self._popup_close.setToolTip("关闭预览")
        self._popup_close.setAccessibleName("关闭预览")
        self._popup_close.setFocusPolicy(Qt.NoFocus)
        self._popup_close.setFixedSize(28, 28)
        self._popup_close.clicked.connect(self._close_preview)
        popup_header.addWidget(self._popup_close)
        self._popup_stack = QStackedWidget(self._preview_popup)
        self._popup_empty = QLabel("暂无预览", self._preview_popup)
        self._popup_empty.setAlignment(Qt.AlignCenter)
        self._popup_empty.setObjectName("previewEmpty")
        self._popup_text = QTextBrowser(self._preview_popup)
        self._popup_text.setOpenExternalLinks(False)
        self._popup_text.setReadOnly(True)
        self._popup_text.setFrameStyle(QFrame.NoFrame)
        self._popup_text.setObjectName("previewText")
        self._popup_image = QLabel(self._preview_popup)
        self._popup_image.setAlignment(Qt.AlignCenter)
        self._popup_image.setObjectName("previewImage")
        self._popup_stack.addWidget(self._popup_empty)
        self._popup_stack.addWidget(self._popup_text)
        self._popup_stack.addWidget(self._popup_image)
        self._popup_stack.setCurrentWidget(self._popup_empty)
        popup_body = QVBoxLayout(self._preview_popup)
        popup_body.setContentsMargins(10, 10, 10, 10)
        popup_body.setSpacing(8)
        popup_body.addLayout(popup_header)
        popup_body.addWidget(self._popup_stack)

        self._preview_resize_timer = QTimer(self)
        self._preview_resize_timer.setSingleShot(True)
        self._preview_resize_timer.setInterval(80)
        self._preview_resize_timer.timeout.connect(self._refresh_image_previews)

        self._resize_save_timer = QTimer(self)
        self._resize_save_timer.setSingleShot(True)
        self._resize_save_timer.setInterval(400)
        self._resize_save_timer.timeout.connect(self._emit_resized)

        title_bar = QHBoxLayout()
        title_bar.setSpacing(6)
        self._logo = QLabel(card)
        self._logo.setObjectName("brand")
        self._logo.setFixedSize(30, 30)
        self._logo.setAlignment(Qt.AlignCenter)
        title_bar.addWidget(self._logo)
        self._title = QLabel("ClipHist", card)
        self._title.setObjectName("title")
        title_bar.addWidget(self._title)
        title_bar.addStretch(1)
        self._status_dot = QLabel(card)
        self._status_dot.setObjectName("statusDot")
        self._status_dot.setFixedSize(7, 7)
        title_bar.addWidget(self._status_dot)
        self._status = QLabel("", card)
        self._status.setObjectName("status")
        title_bar.addWidget(self._status)
        self._btn_pause = QToolButton(card)
        self._btn_pause.setVisible(on_toggle_pause is not None)
        self._btn_pause.clicked.connect(lambda: self._on_toggle_pause() if self._on_toggle_pause else None)
        title_bar.addWidget(self._btn_pause)
        sep = QFrame(card)
        sep.setObjectName("headerRule")
        sep.setFixedSize(1, 16)
        title_bar.addWidget(sep)
        self._btn_share = QToolButton(card)
        self._btn_share.setObjectName("btnShare")
        self._btn_share.setText("小米互传")
        self._btn_share.setAccessibleName("小米互传，接收手机文件")
        self._btn_share.setToolTip("小米互传，打开后手机可发现本机 10 分钟")
        self._btn_share.setFixedHeight(32)
        self._btn_share.setIconSize(QSize(17, 17))
        self._btn_share.clicked.connect(lambda: self._open_share())
        title_bar.addWidget(self._btn_share)
        self._btn_settings = QToolButton(card)
        self._btn_settings.setAccessibleName("设置")
        self._btn_settings.setToolTip("设置")
        self._btn_settings.clicked.connect(lambda: self._on_open_settings() if self._on_open_settings else None)
        title_bar.addWidget(self._btn_settings)
        self._btn_close = QToolButton(card)
        self._btn_close.setObjectName("btnWinClose")
        self._btn_close.setToolTip("隐藏面板（Esc），后台继续记录")
        self._btn_close.setAccessibleName("隐藏面板")
        self._btn_close.clicked.connect(self.hide)

        self._btn_more = QToolButton(card)
        self._btn_more.setAccessibleName("更多操作")
        self._btn_more.setToolTip("更多操作")
        self._btn_more.setPopupMode(QToolButton.InstantPopup)
        self._more_menu = QMenu(self._btn_more)
        self._act_copy_only = self._more_menu.addAction("仅复制所选内容（Ctrl+Enter）")
        self._act_copy_only.triggered.connect(lambda: self._activate_current(paste_override=False))
        self._act_edit = self._more_menu.addAction("编辑文本")
        self._act_edit.triggered.connect(self._edit_current_text)
        self._act_favorite = self._more_menu.addAction("收藏所选记录（Alt+F）")
        self._act_favorite.triggered.connect(self._toggle_current_favorite)
        self._act_prompt = self._more_menu.addAction("存为提示词…", self._prompt_action)
        self._act_pin = self._more_menu.addAction("置顶提示词", self._pin_prompt)
        self._act_delete_prompt = self._more_menu.addAction("删除提示词…", self._delete_prompt)
        self._more_menu.addSeparator()
        self._more_menu.addAction("小米互传…", self._open_share)
        self._act_help = self._more_menu.addAction("使用指南")
        self._act_help.triggered.connect(self._show_help)
        self._act_clear = self._more_menu.addAction("清空历史…")
        self._act_clear.setVisible(self._on_clear is not None)
        self._act_clear.triggered.connect(lambda: self._on_clear() if self._on_clear else None)
        self._btn_more.setMenu(self._more_menu)
        title_bar.addWidget(self._btn_more)
        title_bar.addWidget(self._btn_close)
        for button in (self._btn_pause, self._btn_settings, self._btn_more, self._btn_close):
            if button is not self._btn_close:
                button.setObjectName("btnHeader")
            button.setFixedSize(32, 32)
            button.setIconSize(QSize(18, 18))

        search_row = QHBoxLayout()
        search_row.setSpacing(10)
        search_row.addWidget(self._search, 1)
        search_row.addWidget(self._btn_more_types)
        search_row.addWidget(self._btn_new_prompt)

        # Multi-selection tools appear only when relevant.
        self._batch_bar = QWidget(card)
        toolbar = QHBoxLayout(self._batch_bar)
        toolbar.setContentsMargins(0, 0, 0, 0)
        self._selection_label = QLabel("", self._batch_bar)
        self._selection_label.setObjectName("selectionLabel")
        toolbar.addWidget(self._selection_label)
        toolbar.addStretch(1)
        self._btn_batch_send = QToolButton(self._batch_bar)
        self._btn_batch_send.setObjectName("btnAction")
        self._btn_batch_send.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._btn_batch_send.setIconSize(QSize(15, 15))
        self._btn_batch_send.setText("发送")
        self._btn_batch_send.clicked.connect(lambda: self._open_share(True, quick=True))
        toolbar.addWidget(self._btn_batch_send)
        self._btn_top = QToolButton(self._batch_bar)
        self._btn_top.setObjectName("btnAction")
        self._btn_top.setText("移到最前")
        self._btn_top.clicked.connect(self._move_selected_favorites_to_top)
        toolbar.addWidget(self._btn_top)
        self._btn_del_fav = QToolButton(self._batch_bar)
        self._btn_del_fav.setObjectName("btnDangerAction")
        self._btn_del_fav.setText("移出收藏")
        self._btn_del_fav.clicked.connect(self._remove_selected_favorites)
        toolbar.addWidget(self._btn_del_fav)
        self._btn_del_history = QToolButton(self._batch_bar)
        self._btn_del_history.setObjectName("btnDangerAction")
        self._btn_del_history.setText("删除所选…")
        self._btn_del_history.clicked.connect(self._delete_selected_history)
        toolbar.addWidget(self._btn_del_history)
        self._batch_bar.hide()
        self._tabs.currentChanged.connect(self._on_tab_changed)

        self._empty = QWidget(card)
        empty_layout = QVBoxLayout(self._empty)
        empty_layout.setSpacing(6)
        empty_layout.addStretch(1)
        self._empty_icon = QLabel(self._empty)
        self._empty_icon.setObjectName("emptyIcon")
        self._empty_icon.setAlignment(Qt.AlignCenter)
        self._empty_icon.setFixedSize(48, 48)
        empty_layout.addWidget(self._empty_icon, 0, Qt.AlignHCenter)
        self._empty_title = QLabel(self._empty)
        self._empty_title.setObjectName("emptyTitle")
        self._empty_title.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(self._empty_title)
        self._empty_state = QLabel("", self._empty)
        self._empty_state.setObjectName("emptyState")
        self._empty_state.setAlignment(Qt.AlignCenter)
        self._empty_state.setWordWrap(True)
        empty_layout.addWidget(self._empty_state)
        empty_layout.addStretch(1)

        footer = QHBoxLayout()
        footer.setSpacing(6)
        self._keyboard_hint = QLabel(card)
        self._keyboard_hint.setObjectName("keyboardHint")
        self._keyboard_hint.setMinimumWidth(0)
        for widget in self._lists:
            widget.drag_status.connect(self.set_status_hint)
        footer.addWidget(self._keyboard_hint, 1)
        self._btn_prompt = QToolButton(card)
        self._btn_prompt.setObjectName("btnText")
        self._btn_prompt.clicked.connect(self._prompt_action)
        self._btn_preview_mode = QToolButton(card)
        self._btn_preview_mode.setObjectName("btnText")
        self._btn_preview_mode.clicked.connect(self._toggle_preview)
        self._btn_send = QToolButton(card)
        self._btn_send.setObjectName("btnText")
        self._btn_send.setText("发送")
        self._btn_send.setAccessibleName("用小米互传发送所选内容")
        self._btn_send.setToolTip("用小米互传发送所选内容（Alt+S），手机也可向本机发送")
        self._btn_send.setContextMenuPolicy(Qt.CustomContextMenu)
        self._btn_send.customContextMenuRequested.connect(self._show_send_button_menu)
        self._btn_send.clicked.connect(lambda: self._open_share(True, quick=True))
        for button in (self._btn_prompt, self._btn_send, self._btn_preview_mode):
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            button.setIconSize(QSize(17, 17))
            button.setFixedHeight(38)
            footer.addWidget(button)
        self._btn_activate = QPushButton(card)
        self._btn_activate.setObjectName("btnPrimary")
        self._btn_activate.setLayoutDirection(Qt.RightToLeft)
        self._btn_activate.setMinimumSize(122, 42)
        self._btn_activate.setAutoDefault(False)
        self._btn_activate.clicked.connect(lambda: self._activate_current())
        footer.addStretch(0)
        footer.addWidget(self._btn_activate)
        nav_line = QFrame(card)
        footer_line = QFrame(card)
        for rule in (nav_line, footer_line):
            rule.setObjectName("rule")
            rule.setFixedHeight(1)

        body = QVBoxLayout(card)
        self._body_layout = body
        body.setContentsMargins(16, 12, 16, 14)
        body.setSpacing(9)
        body.addLayout(title_bar)
        body.addLayout(search_row)
        nav = QVBoxLayout()
        nav.setSpacing(0)
        nav.addWidget(self._navigation)
        nav.addWidget(nav_line)
        body.addLayout(nav)
        body.addWidget(self._categories)
        body.addWidget(self._batch_bar)
        body.addWidget(self._tabs, 1)
        body.addWidget(self._empty, 1)
        body.addLayout(pager)
        body.addWidget(footer_line)
        body.addLayout(footer)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.addWidget(card)

        self.setMinimumSize(400, 440)
        # QSizeGrip must be child of the top-level widget (self), not card,
        # so its coordinate space matches self.width()/height() used in resizeEvent.
        self._grip = QSizeGrip(self)
        self._grip.raise_()
        self.set_theme(self._theme_mode)
        self._btn_preview_mode.setText("预览")
        self._btn_preview_mode.setToolTip("空格切换小窗预览，Ctrl+悬停临时预览")
        self.set_status_hint("")
        self._apply_filter()
        for control in (*self.findChildren(QAbstractButton), self._navigation, self._categories.tabs):
            control.setCursor(Qt.PointingHandCursor)
        focus_order = (
            self._search, self._btn_more_types, self._btn_new_prompt, self._navigation,
            self._categories.tabs, self._categories.manage, self._btn_batch_send, self._btn_top,
            self._btn_del_fav, self._btn_del_history, *self._lists, self._btn_prev_page,
            self._btn_next_page, self._btn_prompt, self._btn_send, self._btn_preview_mode,
            self._btn_activate, self._btn_pause, self._btn_share, self._btn_settings,
            self._btn_more, self._btn_close,
        )
        for first, second in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(first, second)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            app.applicationStateChanged.connect(self._on_application_state_changed)

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self._sync_status()

    def set_data(self, items: list[ClipboardItem], favorites: list[tuple[str, ClipboardItem]]) -> None:
        prev_len = len(self._all_items)
        favs_changed = favorites is not self._favorites
        self._all_items = items
        self._favorites = favorites
        self._data_version += 1
        if favs_changed:
            self._fav_id_set = {fid for fid, _ in favorites}
        self._live_keys_dirty = True
        # Prune text caches lazily to avoid O(N) rebuilds on every single copy event.
        if (
            len(self._row_text_cache) > 2048
            or len(self._search_cache) > 2048
            or (prev_len > 0 and len(items) == 0)
            or self._visual_blob_waiting
            or self._visual_blob_pending
            or self._visual_blob_cache
        ):
            live_keys = self._ensure_live_keys()
            if len(self._row_text_cache) > 2048 or (prev_len > 0 and len(items) == 0):
                self._row_text_cache = {k: v for k, v in self._row_text_cache.items() if k in live_keys}
            if len(self._search_cache) > 2048 or (prev_len > 0 and len(items) == 0):
                self._search_cache = {k: v for k, v in self._search_cache.items() if k in live_keys}
            if self._visual_blob_waiting:
                self._visual_blob_waiting.intersection_update(live_keys)
            if self._visual_blob_pending:
                self._visual_blob_pending.intersection_update(live_keys)
            if self._visual_blob_cache:
                self._visual_blob_cache = OrderedDict(
                    (key, item) for key, item in self._visual_blob_cache.items() if key in live_keys
                )
                self._visual_blob_cache_bytes = sum(
                    len(item.raw_bytes or b"") + len(item.image_bytes or b"")
                    for item in self._visual_blob_cache.values()
                )
        if self.isVisible():
            self._apply_filter()

    def _ensure_live_keys(self) -> set[tuple]:
        if self._live_keys_dirty:
            live_keys = {(item.record_key, item._fingerprint) for item in self._all_items}
            if self._favorites:
                live_keys.update((item.record_key, item._fingerprint) for _, item in self._favorites)
            self._live_keys = live_keys
            self._live_keys_dirty = False
        return self._live_keys

    def prewarm(self) -> None:
        """Warm up native window handle, layout, font shaping, and SVG icon cache away from Alt+C."""
        if self._panel_closed:
            return
        try:
            self.winId()
        except Exception:
            pass
        colors = self._colors
        dpr = self._image_dpr(self)
        for kind in ("text", "files", "link", "image", "html", "rtf"):
            type_icon(kind, colors["icon"], 20, dpr)
        type_icon("star", colors["muted"], 18, dpr, False)
        type_icon("star", colors["star"], 18, dpr, True)
        if not self.isVisible():
            try:
                self._apply_filter(reset_selection=True)
                if not self._prewarmed_grab:
                    self._prewarmed_grab = True
                    self.ensurePolished()
                    self.grab()
            except Exception:
                pass

    def apply_configured_size(self, width: int, height: int) -> None:
        self._programmatic_resize = True
        try:
            self.resize(width, height)
        finally:
            self._programmatic_resize = False

    def set_status_hint(self, message: str) -> None:
        self._keyboard_hint.setText(message or "Tab 切换   ·   ↑ ↓ 选择")

    def _emit_resized(self) -> None:
        if self._on_resize is not None and not self._panel_closed:
            self._on_resize(self.width(), self.height())

    def set_items(self, items: list[ClipboardItem]) -> None:
        self.set_data(items, self._favorites)

    def set_favorites(self, favorites: list[tuple[str, ClipboardItem]]) -> None:
        self.set_data(self._all_items, favorites)

    @staticmethod
    def _item_cache_key(item: ClipboardItem) -> tuple:
        return (item.record_key, item._fingerprint)

    def _is_live_item_key(self, key: tuple) -> bool:
        return key in self._ensure_live_keys()

    def _cache_visual_blob(self, key: tuple, item: ClipboardItem) -> None:
        previous = self._visual_blob_cache.pop(key, None)
        if previous is not None:
            self._visual_blob_cache_bytes -= len(previous.raw_bytes or b"") + len(previous.image_bytes or b"")
        self._visual_blob_cache[key] = item
        self._visual_blob_cache_bytes += len(item.raw_bytes or b"") + len(item.image_bytes or b"")
        while self._visual_blob_cache_bytes > self._visual_blob_cache_limit and len(self._visual_blob_cache) > 1:
            _, evicted = self._visual_blob_cache.popitem(last=False)
            self._visual_blob_cache_bytes -= len(evicted.raw_bytes or b"") + len(evicted.image_bytes or b"")

    def _schedule_visual_blob_load(self, item: ClipboardItem) -> None:
        if self._panel_closed or self._load_blobs is None or self._blob_load_failed(item):
            return
        key = self._item_cache_key(item)
        if key in self._visual_blob_pending or key in self._visual_blob_waiting:
            return
        self._visual_blob_pending.add(key)
        QTimer.singleShot(0, lambda key=key, item=item: self._load_visual_blob(key, item))

    def _load_visual_blob(self, key: tuple, item: ClipboardItem) -> None:
        self._visual_blob_pending.discard(key)
        if self._panel_closed or not self._is_live_item_key(key) or self._load_blobs is None:
            return
        try:
            loaded = self._load_blobs(item)
        except Exception:
            loaded = item
        if loaded is not None and not loaded.needs_blob_load and (
            loaded.raw_bytes is not None or loaded.image_bytes is not None
        ):
            self._cache_visual_blob(key, loaded)
            self.notify_blob_loaded()
        elif loaded is not None and loaded.needs_blob_load and not self._blob_load_failed(item):
            # The application loader has queued the DB read. Wait for its
            # notify_blob_loaded() callback instead of triggering an immediate
            # repaint loop on the UI thread.
            self._visual_blob_waiting.add(key)

    def _request_thumbnail(self, item: ClipboardItem, size: int, dpr: float) -> QPixmap | None:
        source_key = self._item_cache_key(item)
        key = _ImageDecodeQueue.make_key(source_key, "thumb", size, size, dpr)
        cached = self._image_decode.cached(key)
        if cached is not None:
            return cached
        loaded = self._visual_blob_cache.get(source_key)
        if loaded is not None:
            self._visual_blob_cache.move_to_end(source_key)
            item = loaded
        raw = item.raw_bytes
        if not raw:
            if item.needs_blob_load:
                self._schedule_visual_blob_load(item)
            return None
        return self._image_decode.request(key, raw, size, size, dpr)

    @staticmethod
    def _image_target_size(stack: QStackedWidget, docked: bool) -> tuple[int, int]:
        width = int(stack.width())
        height = int(stack.height())
        if width <= 0:
            width = 620 if not docked else 420
        if height <= 0:
            height = 350 if not docked else 140
        # A preview never needs an unbounded source-sized pixmap.  The worker
        # still decodes the source DIB, but the retained result stays small.
        return min(width, 1600), min(height, 1200)

    def _image_dpr(self, widget: QWidget) -> float:
        try:
            return max(1.0, float(widget.devicePixelRatioF()))
        except Exception:
            return 1.0

    def _set_image_waiting(
        self,
        image_label: QLabel,
        stack: QStackedWidget,
        text: str,
    ) -> None:
        image_label.clear()
        image_label.setText(text)
        stack.setCurrentWidget(image_label)

    def _on_image_decode_ready(self, key: tuple, pixmap: QPixmap | None) -> None:
        if self._panel_closed:
            return
        self._list_all.viewport().update()
        self._list_fav.viewport().update()

        if key == self._popup_image_key:
            self._popup_image_data = pixmap
            if pixmap is None:
                self._set_image_waiting(self._popup_image, self._popup_stack, "图片预览不可用")
            else:
                self._popup_image.clear()
                self._popup_image.setPixmap(pixmap)
                self._popup_stack.setCurrentWidget(self._popup_image)

    def notify_blob_loaded(self) -> None:
        """Repaint placeholders after an asynchronous payload load completes."""
        if self._panel_closed:
            return
        self._visual_blob_waiting.clear()
        self._list_all.viewport().update()
        self._list_fav.viewport().update()
        if self._share_dialog is not None and self._share_dialog.phase == "prepare":
            self._share_dialog._load()
        if self._preview_open:
            self._update_preview(force=True)
        elif self._preview_popup.isVisible() and self._popup_item is not None:
            self._show_preview_popup(self._popup_item, force=True)

    def _ensure_blobs(self, it: ClipboardItem) -> ClipboardItem:
        """Load blob data on-demand from the DB via the callback."""
        if not it.needs_blob_load or self._load_blobs is None:
            return it
        return self._load_blobs(it)

    def toggle_visible(self) -> None:
        if self.isVisible():
            self.hide()
            return
        self._show_near_cursor()

    def _show_near_cursor(self) -> None:
        if not self._keep_open_after_favorite_drop:
            self._filter_timer.stop()
            with QSignalBlocker(self._search):
                self._search.clear()
            self._sync_search_key()
            self._active_category = "all"
            self._sync_more_types()
            self._categories.reset_filter()
            self._show_filtered_tab(self._last_clipboard_tab, reset_selection=True)

        cursor_pos = QCursor.pos()
        screen = QGuiApplication.screenAt(cursor_pos) or QGuiApplication.primaryScreen()
        screen_geo = screen.availableGeometry()

        x = max(screen_geo.left(), min(cursor_pos.x() - self.width() // 2, screen_geo.right() + 1 - self.width()))
        y = max(screen_geo.top(), min(cursor_pos.y() + 18, screen_geo.bottom() + 1 - self.height()))
        self.move(x, y)

        self._auto_hide_timer.stop()
        self._was_active = False
        self._shown_monotonic = monotonic()
        self._prev_mouse_down = self._is_mouse_button_down()
        self._focus_watch_timer.start()
        self.show()
        self.raise_()
        self.activateWindow()
        if self.isActiveWindow():
            self._was_active = True
        self._search.setFocus()
        QTimer.singleShot(0, self._search.setFocus)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        card_rect = self._card.geometry()
        for expand, alpha in ((8, 5), (6, 9), (4, 14), (2, 20)):
            painter.setBrush(QColor(20, 37, 63, alpha))
            painter.drawRoundedRect(
                card_rect.adjusted(-expand, -expand + 2, expand, expand + 2),
                16 + expand // 2,
                16 + expand // 2,
            )
        painter.end()

    def keyPressEvent(self, event):  # type: ignore[override]
        if event.key() == Qt.Key_F and event.modifiers() & Qt.ControlModifier:
            self._search.setFocus()
            self._search.selectAll()
            return
        if event.key() == Qt.Key_Escape:
            if self._preview_open:
                self._close_preview()
            else:
                self.hide()
            return
        if event.key() == Qt.Key_F and event.modifiers() & Qt.AltModifier:
            self._toggle_current_favorite()
            return
        if event.key() == Qt.Key_Delete:
            self._delete_current()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.hasFocus():
            paste_override = False if event.modifiers() & Qt.ControlModifier else None
            self._activate_current(paste_override=paste_override)
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):  # type: ignore[override]
        super().resizeEvent(event)
        try:
            grip_size = self._grip.sizeHint()
            # root layout has 10px margins for drop shadow; align grip with card corner
            self._grip.move(
                self.width() - grip_size.width() - 10,
                self.height() - grip_size.height() - 10,
            )
            self._grip.raise_()
        except Exception:
            pass
        self._render_popup_image()
        if hasattr(self, "_body_layout"):
            self._body_layout.setSpacing(5 if self.height() < 500 else 9)
            self._sync_compact_layout()
            if self._preview_popup.isVisible() and self._popup_item is not None:
                self._position_preview_popup()
        preview_resize_timer = getattr(self, "_preview_resize_timer", None)
        if preview_resize_timer is not None:
            preview_resize_timer.start()
        if (
            self.isVisible()
            and not self._programmatic_resize
            and self._on_resize is not None
            and hasattr(self, "_resize_save_timer")
        ):
            self._resize_save_timer.start()

    def moveEvent(self, event) -> None:  # type: ignore[override]
        super().moveEvent(event)
        if hasattr(self, "_preview_popup") and self._preview_popup.isVisible() and self._popup_item is not None:
            self._position_preview_popup()

    def showEvent(self, event) -> None:  # type: ignore[override]
        self._panel_closed = False
        self._image_decode.reopen()
        self._shown_monotonic = monotonic()
        self._prev_mouse_down = self._is_mouse_button_down()
        self._focus_watch_timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # type: ignore[override]
        # Keep an open ShareDialog independent when hiding the clipboard panel
        # (e.g. opened from Explorer/tray or switching windows to drag files).
        self._auto_hide_timer.stop()
        self._focus_watch_timer.stop()
        self._was_active = False
        self._keep_open_after_favorite_drop = False
        for widget in self._lists:
            widget.cancel_pending_drag()
        self._visual_blob_pending.clear()
        self._visual_blob_waiting.clear()
        self.set_status_hint("")
        self._close_preview()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # type: ignore[override]
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                self._was_active = True
                self._keep_open_after_favorite_drop = False
                self._auto_hide_timer.stop()
            elif self._was_active and self.isVisible():
                self._auto_hide_timer.start()

    def _on_application_state_changed(self, state: Qt.ApplicationState) -> None:
        if state != Qt.ApplicationState.ApplicationActive and self._was_active and self.isVisible():
            self._auto_hide_timer.start()

    def _on_favorite_file_copied(self) -> None:
        if self.isVisible() and self._tabs.currentIndex() == FAVORITES:
            # The drop target can keep foreground focus until the next click.
            self._keep_open_after_favorite_drop = True
            self._auto_hide_timer.stop()

    def _foreground_pid(self) -> int | None:
        if os.name != "nt":
            return None
        try:
            u = _get_win_user32()
            if u is None:
                return None
            fg = u.GetForegroundWindow()
            if not fg:
                return None
            pid = ctypes.c_uint32(0)
            u.GetWindowThreadProcessId(ctypes.c_void_p(int(fg)), ctypes.byref(pid))
            return int(pid.value) or None
        except Exception:
            return None

    def _is_mouse_button_down(self) -> bool:
        if os.name != "nt":
            return False
        try:
            u = _get_win_user32()
            if u is None:
                return False
            return bool((u.GetAsyncKeyState(0x01) & 0x8000) or (u.GetAsyncKeyState(0x02) & 0x8000))
        except Exception:
            return False

    def _poll_external_focus(self) -> None:
        if self._panel_closed or not self.isVisible():
            self._focus_watch_timer.stop()
            return
        mouse_down = self._is_mouse_button_down()
        new_click = mouse_down and not self._prev_mouse_down
        self._prev_mouse_down = mouse_down

        fg_pid = self._foreground_pid()
        my_pid = self._my_pid
        if fg_pid == my_pid:
            self._was_active = True
        elif fg_pid is not None and self._was_active and not self._keep_open_after_favorite_drop:
            self._auto_hide_if_inactive(force_external=True)
            return

        if new_click and monotonic() - self._shown_monotonic >= 0.12:
            cursor = QCursor.pos()
            in_panel = self.frameGeometry().contains(cursor)
            in_preview = self._preview_popup.isVisible() and self._preview_popup.frameGeometry().contains(cursor)
            if not in_panel and not in_preview:
                self._auto_hide_if_inactive(force_external=True)

    def _auto_hide_if_inactive(self, *, force_external: bool = False) -> None:
        if self._panel_closed or not self.isVisible():
            return
        if not force_external and (
            self._keep_open_after_favorite_drop or not self._was_active or self.isActiveWindow()
        ):
            return
        if any(widget._drag_starting for widget in self._lists):
            return
        if QApplication.activePopupWidget() is not None or QApplication.activeModalWidget() is not None:
            return
        active = QApplication.activeWindow()
        if active is not None:
            if not force_external and (active is self or active is self._preview_popup):
                return
            if active is not self and (self.isAncestorOf(active) or active.parentWidget() is self):
                return
        self._last_auto_hide_monotonic = monotonic()
        self.hide()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._panel_closed = True
        if self._share_dialog is not None:
            self._share_dialog.reject()
        self._auto_hide_timer.stop()
        self._focus_watch_timer.stop()
        app = QApplication.instance()
        if app is not None:
            try:
                app.applicationStateChanged.disconnect(self._on_application_state_changed)
            except (RuntimeError, TypeError):
                pass
        self._filter_timer.stop()
        self._preview_resize_timer.stop()
        self._resize_save_timer.stop()
        self._visual_blob_pending.clear()
        self._visual_blob_waiting.clear()
        self._image_decode.close()
        self._preview_popup.hide()
        super().closeEvent(event)

    def mousePressEvent(self, event):  # type: ignore[override]
        if event.button() == Qt.LeftButton:
            pos = event.position()
            # Don't intercept clicks in the grip area (bottom-right 24x24 px)
            grip_size = self._grip.sizeHint()
            in_grip = (
                pos.x() >= self.width() - grip_size.width() - 10
                and pos.y() >= self.height() - grip_size.height() - 10
            )
            if not in_grip and pos.y() <= 58:
                self._drag_pos = QPoint(int(event.globalPosition().x()), int(event.globalPosition().y()))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # type: ignore[override]
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            current = QPoint(int(event.globalPosition().x()), int(event.globalPosition().y()))
            delta = current - self._drag_pos
            self.move(self.pos() + delta)
            self._drag_pos = current
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # type: ignore[override]
        if event.button() == Qt.LeftButton:
            self._drag_pos = None
        super().mouseReleaseEvent(event)

    @staticmethod
    def _inline_send_rect(widget: QListWidget, widget_item: QListWidgetItem) -> QRect:
        rect = widget.visualItemRect(widget_item)
        mid = rect.center().y()
        return QRect(rect.right() - 70, mid - 13, 26, 26)

    def eventFilter(self, obj, event):  # type: ignore[override]
        if obj is self._search and event.type() == QEvent.Type.Resize:
            self._sync_search_key()
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.LeftButton:
            self._pressed_inline_send = None
            if event.modifiers() == Qt.NoModifier:
                for widget in self._lists:
                    if obj is widget.viewport():
                        pos = event.position().toPoint()
                        widget_item = widget.itemAt(pos)
                        if widget_item is not None and self._inline_send_rect(widget, widget_item).contains(pos):
                            self._pressed_inline_send = (widget, widget.row(widget_item))
                            return True
        if event.type() in (QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick) and event.button() == Qt.LeftButton:
            if event.type() == QEvent.Type.MouseButtonRelease and self._ignore_star_release:
                self._ignore_star_release = False
                self._pressed_inline_send = None
                if any(obj is widget.viewport() for widget in self._lists):
                    return True
            for widget in self._lists:
                if obj is widget.viewport():
                    pos = event.position().toPoint()
                    vp_w = widget.viewport().width()
                    if pos.x() >= vp_w - 44 and (widget is self._list_prompts or self._toggle_favorite is not None):
                        self._pressed_inline_send = None
                        widget_item = widget.itemAt(pos)
                        if widget_item is not None:
                            if event.type() == QEvent.Type.MouseButtonDblClick:
                                self._ignore_star_release = True
                            elif widget is self._list_prompts:
                                widget.setCurrentItem(widget_item)
                                self._pin_prompt()
                            elif widget is self._list_fav:
                                fav_id = widget_item.data(ROLE_FAV_ID)
                                if isinstance(fav_id, str) and (
                                    self._remove_favorites is not None or self._remove_favorite is not None
                                ):
                                    self._confirm_and_remove_favorites([fav_id])
                                elif (
                                    QMessageBox.question(
                                        self,
                                        "移出收藏",
                                        "确定将所选 1 条内容移出收藏夹吗？\n\n历史记录中的相同内容不会被删除。",
                                        QMessageBox.Yes | QMessageBox.No,
                                        QMessageBox.No,
                                    )
                                    == QMessageBox.Yes
                                ):
                                    self._toggle_item_favorite(widget_item.data(ROLE_ITEM))
                            else:
                                self._toggle_item_favorite(widget_item.data(ROLE_ITEM))
                            return True
                    else:
                        pressed = self._pressed_inline_send
                        self._pressed_inline_send = None
                        widget_item = widget.itemAt(pos)
                        if (
                            widget_item is not None
                            and event.modifiers() == Qt.NoModifier
                            and self._inline_send_rect(widget, widget_item).contains(pos)
                        ):
                            if event.type() == QEvent.Type.MouseButtonDblClick:
                                self._ignore_star_release = True
                                return True
                            if pressed == (widget, widget.row(widget_item)):
                                item = widget_item.data(ROLE_ITEM)
                                if item is not None:
                                    self._open_share_items([item], quick=True)
                                return True

        if (
            event.type() == QEvent.Type.InputMethod
            and obj in self._lists
            and self._panel_has_focus()
        ):
            committed = event.commitString()
            if committed:
                self._search.setFocus()
                self._search.insert(committed)
                return True

        if event.type() == QEvent.Type.KeyPress:
            # During the first events of a modal window, focusWidget can still
            # point at the panel. Never route editor shortcuts to clipboard actions.
            if (not isinstance(obj, QWidget) or obj.window() is not self
                    or QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None):
                return super().eventFilter(obj, event)
            key = event.key()
            content_focus = obj is self._search or obj in self._lists or any(obj is w.viewport() for w in self._lists)
            main_focus = self._panel_has_focus() and QApplication.focusWidget().window() is self
            modifiers = event.modifiers()
            if main_focus and modifiers == Qt.ControlModifier:
                if key in (Qt.Key_1, Qt.Key_2, Qt.Key_3):
                    self._tabs.setCurrentIndex(key - Qt.Key_1)
                    self._search.setFocus()
                    self._search.selectAll()
                    return True
                if key == Qt.Key_N:
                    self._open_prompt()
                    return True
            if main_focus and key == Qt.Key_F2 and self._tabs.currentIndex() == PROMPTS:
                self._prompt_action()
                return True
            if main_focus and key == Qt.Key_F and modifiers & Qt.ControlModifier and not modifiers & (Qt.AltModifier | Qt.MetaModifier):
                self._search.setFocus()
                self._search.selectAll()
                return True
            if main_focus and key == Qt.Key_S and modifiers == Qt.AltModifier:
                self._open_share(True, quick=True)
                return True
            if main_focus and key == Qt.Key_F and modifiers == Qt.AltModifier:
                self._toggle_current_favorite()
                return True
            if main_focus and key == Qt.Key_Escape:
                if self._preview_open:
                    self._close_preview()
                else:
                    self.hide()
                return True
            if main_focus and content_focus and obj is not self._search and key == Qt.Key_Delete and modifiers == Qt.NoModifier:
                self._delete_current()
                return True
            if (
                main_focus
                and key == Qt.Key_Control
                and not self._preview_open
                and obj is not self._search
                and QApplication.mouseButtons() == Qt.NoButton
            ):
                widget = self._current_list()
                self._preview_at_position(widget, widget.viewport().mapFromGlobal(QCursor.pos()))
            if main_focus and key in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() & Qt.ControlModifier:
                self._activate_current(paste_override=False)
                return True
            if main_focus and isinstance(obj, QAbstractButton) and obj.hasFocus() and key in (Qt.Key_Return, Qt.Key_Enter):
                obj.click()
                return True
            if (content_focus or obj in (self._navigation, self._categories.tabs)) and key in (Qt.Key_Return, Qt.Key_Enter):
                self._activate_current(paste_override=False if event.modifiers() & Qt.ControlModifier else None)
                return True
            if obj is self._search and key in (Qt.Key_Up, Qt.Key_Down):
                if self._filter_timer.isActive():
                    self._filter_timer.stop()
                    self._apply_filter()
                widget = self._current_list()
                if widget.count():
                    row = widget.currentRow()
                    step = 1 if key == Qt.Key_Down else -1
                    target = 0 if row < 0 else max(0, min(row + step, widget.count() - 1))
                    widget.setCurrentRow(target)
                    widget.scrollToItem(widget.currentItem(), QAbstractItemView.EnsureVisible)
                    widget.setFocus()
                return True
            if main_focus and key == Qt.Key_Space and event.modifiers() == Qt.NoModifier and obj in self._lists:
                self._toggle_preview()
                return True
            if (
                main_focus
                and obj in self._lists
                and modifiers in (Qt.NoModifier, Qt.ShiftModifier)
            ):
                if key == Qt.Key_Backspace:
                    self._search.setFocus()
                    self._search.backspace()
                    return True
                typed = event.text()
                if typed and typed.isprintable() and key != Qt.Key_Space:
                    self._search.setFocus()
                    self._search.insert(typed)
                    return True
            if main_focus and key == Qt.Key_F6:
                self.focusNextPrevChild(not bool(event.modifiers() & Qt.ShiftModifier))
                return True
            if main_focus and key in (Qt.Key_Tab, Qt.Key_Backtab):
                backwards = key == Qt.Key_Backtab or bool(event.modifiers() & Qt.ShiftModifier)
                self._cycle_tabs(-1 if backwards else 1)
                return True

        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.Leave):
            for widget in self._lists:
                if obj is widget.viewport():
                    if event.type() == QEvent.Type.MouseMove:
                        pt = event.position().toPoint()
                        vp_w = widget.viewport().width()
                        if event.buttons() == Qt.NoButton:
                            w_item = widget.itemAt(pt)
                            if w_item is not None and self._inline_send_rect(widget, w_item).contains(pt):
                                if self._hover_zone != "send":
                                    self._hover_zone = "send"
                                    tip = f"一键发给 {self._share_device_name}" if self._share_device_name else "用小米互传发送"
                                    widget.viewport().setToolTip(tip)
                            elif pt.x() >= vp_w - 44 and w_item is not None:
                                if self._hover_zone != "star":
                                    self._hover_zone = "star"
                                    widget.viewport().setToolTip("置顶" if widget is self._list_prompts else "收藏 / 取消收藏")
                            elif self._hover_zone:
                                self._hover_zone = ""
                                widget.viewport().setToolTip("")
                        if event.modifiers() & Qt.ControlModifier and event.buttons() == Qt.NoButton:
                            self._preview_at_position(widget, pt)
                        elif self._preview_hover:
                            self._hide_preview_popup()
                    else:
                        if self._hover_zone:
                            self._hover_zone = ""
                            widget.viewport().setToolTip("")
                        if self._preview_hover:
                            self._hide_preview_popup()
        if event.type() == QEvent.Type.KeyRelease and event.key() == Qt.Key_Control and self._preview_hover:
            self._hide_preview_popup()
        return super().eventFilter(obj, event)

    def _panel_has_focus(self) -> bool:
        if not self.isVisible():
            return False
        fw = QApplication.focusWidget()
        if fw is None:
            return False
        return fw is self or self.isAncestorOf(fw)

    def _cycle_tabs(self, step: int) -> None:
        count = self._tabs.count()
        if count <= 1:
            return
        search_focus = self._search.hasFocus()
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._apply_filter()
        idx = (self._tabs.currentIndex() + step) % count
        self._tabs.setCurrentIndex(idx)
        current = self._current_list()
        if current.count() > 0 and current.currentRow() < 0:
            current.setCurrentRow(0)
        # Keep typing into the search field; empty tabs must not lose focus.
        if search_focus or current.count() == 0:
            self._search.setFocus()
        else:
            current.setFocus()

    def _page_count_for(self, total: int) -> int:
        if total <= 0:
            return 0
        return (total + self._PAGE_SIZE - 1) // self._PAGE_SIZE

    def _tab_counts(self) -> tuple[int, int, int]:
        return len(self._filtered_items), len(self._fav_filtered), len(self._prompt_filtered)

    def _sync_pagination(self) -> None:
        index = self._tabs.currentIndex()
        total = self._tab_counts()[index]
        page_count = self._page_count_for(total)
        page_index = self._pages[index]
        for control in (self._btn_prev_page, self._btn_next_page, self._page_label):
            control.setVisible(page_count > 1)

        if total <= 0 or page_count <= 0:
            self._page_label.setText("第 0/0 页")
            self._btn_prev_page.setEnabled(False)
            self._btn_next_page.setEnabled(False)
            return

        self._page_label.setText(f"第 {page_index + 1}/{page_count} 页 · 共 {total} 条")
        self._btn_prev_page.setEnabled(page_index > 0)
        self._btn_next_page.setEnabled(page_index + 1 < page_count)

    def _change_page(self, delta: int) -> None:
        index = self._tabs.currentIndex()
        page_count = self._page_count_for(self._tab_counts()[index])
        target = self._pages[index] + delta
        if 0 <= target < page_count:
            self._pages[index] = target
            self._refresh_lists(preserve_selection=False)

    def _row_text(self, it: ClipboardItem) -> tuple[str, str]:
        cache_key = self._item_cache_key(it)
        cached = self._row_text_cache.get(cache_key)
        if cached is not None:
            return cached
        val = (_favorite_title(it, 150), _secondary_text(it))
        self._row_text_cache[cache_key] = val
        return val

    def _populate_list_item(
        self,
        item: QListWidgetItem,
        fid: str | None,
        it: ClipboardItem,
        favorite: bool,
        prompt: Prompt | None,
    ) -> None:
        item.setData(ROLE_ITEM, it)
        item.setData(ROLE_FAV_ID, fid)
        item.setData(ROLE_IS_FAVORITE, favorite)
        if prompt is not None:
            item.setData(ROLE_PROMPT, prompt)
            title, subtitle = prompt.title, _clean_preview(it)
            if subtitle.startswith(title):
                subtitle = subtitle[len(title):].strip() or f"{len(it.text or ''):,} 字"
            description = ("已置顶，" if prompt.pinned else "") + f"{prompt.category}，{subtitle}"
        else:
            item.setData(ROLE_PROMPT, None)
            title, subtitle = self._row_text(it)
            description = subtitle
        item.setData(ROLE_TITLE, title)
        item.setData(ROLE_SUBTITLE, subtitle)
        item.setData(Qt.AccessibleTextRole, title)
        item.setData(Qt.AccessibleDescriptionRole, description)

    def _refresh_lists(self, preserve_selection: bool = True) -> None:
        active_tab = self._tabs.currentIndex()
        widget = self._current_list()

        def key(widget_item):
            if widget_item is None:
                return None
            prompt = widget_item.data(ROLE_PROMPT)
            if prompt is not None:
                return prompt.id
            favorite_id = widget_item.data(ROLE_FAV_ID)
            if favorite_id is not None:
                return ("favorite", favorite_id)
            value = widget_item.data(ROLE_ITEM)
            return value.record_key if value is not None else None

        count = self._page_count_for(self._tab_counts()[active_tab])
        self._pages[active_tab] = min(self._pages[active_tab], max(0, count - 1))
        start = self._pages[active_tab] * self._PAGE_SIZE
        span = slice(start, start + self._PAGE_SIZE)
        if active_tab == PROMPTS:
            page = [(None, p.item, False, p) for p in self._prompt_filtered[span]]
        elif active_tab == FAVORITES:
            page = [(fid, it, True, None) for fid, it in self._fav_filtered[span]]
        else:
            fav_ids = self._fav_id_set
            if fav_ids:
                page = [
                    (
                        None,
                        it,
                        (it._fingerprint in fav_ids)
                        if it._fingerprint is not None
                        else (self._fav_id_for_item(it, fav_ids) is not None),
                        None,
                    )
                    for it in self._filtered_items[span]
                ]
            else:
                page = [(None, it, False, None) for it in self._filtered_items[span]]
        existing_count = widget.count()
        page_len = len(page)
        prev_page = self._rendered_pages[active_tab]
        mirror_valid = len(prev_page) == existing_count and (
            existing_count == 0 or widget.item(0).data(ROLE_ITEM) is prev_page[0][1]
        )
        if mirror_valid:
            unchanged = existing_count == page_len and all(
                a[1] is b[1] and a[0] == b[0] and a[2] == b[2] and a[3] is b[3]
                for a, b in zip(prev_page, page)
            )
        else:
            unchanged = existing_count == page_len and all(
                widget.item(index).data(ROLE_ITEM) is it
                and widget.item(index).data(ROLE_FAV_ID) == fid
                and bool(widget.item(index).data(ROLE_IS_FAVORITE)) == favorite
                and widget.item(index).data(ROLE_PROMPT) is prompt
                for index, (fid, it, favorite, prompt) in enumerate(page)
            )
        if unchanged:
            if not preserve_selection and existing_count:
                widget.setCurrentRow(0, QItemSelectionModel.ClearAndSelect)
                widget.scrollToTop()
        else:
            selected = {key(item) for item in widget.selectedItems()} if preserve_selection else set()
            current_key = key(widget.currentItem()) if preserve_selection else None
            old_row = widget.currentRow() if preserve_selection else 0
            bar_value = widget.verticalScrollBar().value()
            top_item = widget.itemAt(QPoint(4, 0)) if (preserve_selection and bar_value > 0) else None
            anchor_key = key(top_item) if top_item is not None else None
            anchor_offset = widget.visualItemRect(top_item).top() if top_item is not None else 0

            # Fast path: single-item prepend at row 0 (the most common live clipboard update).
            if mirror_valid:
                is_single_prepend = (
                    active_tab != PROMPTS
                    and existing_count >= 1
                    and page_len >= 2
                    and existing_count >= page_len - 1
                    and all(
                        prev_page[i - 1][1] is page[i][1]
                        and prev_page[i - 1][0] == page[i][0]
                        and prev_page[i - 1][2] == page[i][2]
                        for i in range(1, page_len)
                    )
                )
            else:
                is_single_prepend = (
                    active_tab != PROMPTS
                    and existing_count >= 1
                    and page_len >= 2
                    and existing_count >= page_len - 1
                    and all(
                        widget.item(i - 1).data(ROLE_ITEM) is page[i][1]
                        and widget.item(i - 1).data(ROLE_FAV_ID) == page[i][0]
                        and bool(widget.item(i - 1).data(ROLE_IS_FAVORITE)) == page[i][2]
                        for i in range(1, page_len)
                    )
                )
            widget.setUpdatesEnabled(False)
            widget.blockSignals(True)
            try:
                if is_single_prepend:
                    if existing_count >= page_len:
                        reused = widget.takeItem(page_len - 1)
                    else:
                        reused = QListWidgetItem()
                    fid0, it0, fav0, prompt0 = page[0]
                    self._populate_list_item(reused, fid0, it0, fav0, prompt0)
                    reused.setSelected(False)
                    widget.insertItem(0, reused)
                    while widget.count() > page_len:
                        widget.takeItem(widget.count() - 1)
                    if preserve_selection:
                        if current_key is not None:
                            new_cur = min(old_row + 1, page_len - 1)
                            if key(widget.item(new_cur)) == current_key:
                                widget.setCurrentRow(new_cur, QItemSelectionModel.NoUpdate)
                        if not widget.selectedItems() and page_len:
                            cur = widget.currentItem()
                            if cur is None:
                                widget.setCurrentRow(0, QItemSelectionModel.NoUpdate)
                                cur = widget.currentItem()
                            if cur is not None:
                                cur.setSelected(True)
                        if anchor_key is not None:
                            anchor_item = widget.item(1) if key(widget.item(1)) == anchor_key else None
                            if anchor_item is None:
                                for idx in range(page_len):
                                    cand = widget.item(idx)
                                    if key(cand) == anchor_key:
                                        anchor_item = cand
                                        break
                            if anchor_item is not None:
                                widget.doItemsLayout()
                                widget.scrollToItem(anchor_item, QAbstractItemView.PositionAtTop)
                                bar = widget.verticalScrollBar()
                                bar.setValue(bar.value() - anchor_offset)
                    else:
                        widget.clearSelection()
                        widget.setCurrentRow(0, QItemSelectionModel.ClearAndSelect)
                        widget.scrollToTop()
                else:
                    # In-place reuse of existing QListWidgetItem rows avoids clear() + 100x allocation.
                    while widget.count() > page_len:
                        widget.takeItem(widget.count() - 1)
                    current_row = None
                    anchor_item = None
                    for idx, (fid, it, favorite, prompt) in enumerate(page):
                        if idx < widget.count():
                            item = widget.item(idx)
                            if (
                                not mirror_valid
                                or idx >= len(prev_page)
                                or prev_page[idx][1] is not it
                                or prev_page[idx][0] != fid
                                or prev_page[idx][2] != favorite
                                or prev_page[idx][3] is not prompt
                            ):
                                self._populate_list_item(item, fid, it, favorite, prompt)
                        else:
                            item = QListWidgetItem()
                            self._populate_list_item(item, fid, it, favorite, prompt)
                            widget.addItem(item)
                        item_key = key(item)
                        want_selected = item_key in selected
                        if item.isSelected() != want_selected:
                            item.setSelected(want_selected)
                        if item_key == current_key:
                            current_row = idx
                        if item_key == anchor_key:
                            anchor_item = item
                    if page_len:
                        row = current_row if current_row is not None else max(0, min(old_row, page_len - 1))
                        widget.setCurrentRow(row, QItemSelectionModel.NoUpdate)
                        if not widget.selectedItems():
                            widget.currentItem().setSelected(True)
                    if anchor_item is not None:
                        widget.doItemsLayout()
                        widget.scrollToItem(anchor_item, QAbstractItemView.PositionAtTop)
                        bar = widget.verticalScrollBar()
                        bar.setValue(bar.value() - anchor_offset)
                    elif not preserve_selection:
                        widget.scrollToTop()
            finally:
                widget.blockSignals(False)
                widget.setUpdatesEnabled(True)
            self._rendered_pages[active_tab] = page

        self._sync_tooltips()
        self._sync_pagination()
        self._update_preview()

    def _set_category(self, category: str) -> None:
        self._active_category = category
        self._sync_more_types()
        self._apply_filter()

    @staticmethod
    def _item_display_type(it: ClipboardItem) -> str:
        """Return the precomputed display category for an item."""
        return it.display_type

    def _apply_filter(self, reset_selection: bool = False) -> None:
        q = (self._search.text() or "").strip().lower()
        cat = self._active_category
        prev_q, prev_cat = self._last_filter
        changed = (q, cat) != self._last_filter
        if changed or reset_selection:
            self._pages = [0, 0, 0]
        self._last_filter = (q, cat)

        same_data = self._data_version == self._last_filter_version
        if same_data and not changed:
            self._filter_prompts(q)
            self._sync_tab_labels()
            self._refresh_lists(preserve_selection=not reset_selection)
            return

        self._last_filter_version = self._data_version

        if not q and cat == "all":
            self._filtered_items = self._all_items[:]
            self._fav_filtered = self._favorites[:]
        else:
            # Narrow from previous results when typing extends the prior query on unchanged data.
            narrow = same_data and cat == prev_cat and bool(prev_q) and q.startswith(prev_q)
            src_all = self._filtered_items if narrow else self._all_items
            src_fav = self._fav_filtered if narrow else self._favorites
            search_cache = self._search_cache
            check_cat = cat != "all" and not narrow
            need_file_fallback = bool(q) and ("  " in q or "\t" in q or any(ch.isspace() and ch != " " for ch in q))

            if not q:
                self._filtered_items = [it for it in src_all if it.display_type == cat]
                self._fav_filtered = [(fid, it) for fid, it in src_fav if it.display_type == cat]
            else:
                filtered_all: list[ClipboardItem] = []
                append_all = filtered_all.append
                for it in src_all:
                    if check_cat and it.display_type != cat:
                        continue
                    idx = it._search_index
                    if idx is None:
                        ckey = (it.record_key, it._fingerprint)
                        idx = search_cache.get(ckey)
                        if idx is None:
                            idx = _clean_preview(it, 10_000).lower()
                            search_cache[ckey] = idx
                    if q in idx:
                        append_all(it)
                    elif it.item_type == "files" and (need_file_fallback or it._search_index is None):
                        if any(q in path.lower() for path in (it.file_paths or ())):
                            append_all(it)
                self._filtered_items = filtered_all

                filtered_fav: list[tuple[str, ClipboardItem]] = []
                append_fav = filtered_fav.append
                for pair in src_fav:
                    it = pair[1]
                    if check_cat and it.display_type != cat:
                        continue
                    idx = it._search_index
                    if idx is None:
                        ckey = (it.record_key, it._fingerprint)
                        idx = search_cache.get(ckey)
                        if idx is None:
                            idx = _clean_preview(it, 10_000).lower()
                            search_cache[ckey] = idx
                    if q in idx:
                        append_fav(pair)
                    elif it.item_type == "files" and (need_file_fallback or it._search_index is None):
                        if any(q in path.lower() for path in (it.file_paths or ())):
                            append_fav(pair)
                self._fav_filtered = filtered_fav

        self._filter_prompts(q)
        self._sync_tab_labels()
        self._refresh_lists(preserve_selection=not (changed or reset_selection))

    def _filter_prompts(self, query: str) -> None:
        category = self._categories.current
        self._prompt_filtered = [
            p for p in self._prompts.entries if (not category or p.category == category) and p.matches(query)
        ]

    def _on_prompt_category_changed(self) -> None:
        self._pages[PROMPTS] = 0
        self._filter_prompts(self._search.text().strip().lower())
        self._sync_tab_labels()
        self._refresh_lists(preserve_selection=False)
        if not self._categories.tabs.hasFocus():
            self._search.setFocus()

    def _update_preview(self, force: bool = False) -> None:
        if not self._preview_open:
            return
        item = self._item_at_current_row()
        if item is None:
            self._hide_preview_popup()
        else:
            self._show_preview_popup(item, force=force)

    def _render_popup_image(self) -> None:
        if self._popup_image_data is None:
            return
        self._popup_image.clear()
        self._popup_image.setPixmap(self._popup_image_data)
        self._popup_stack.setCurrentWidget(self._popup_image)

    def _refresh_image_previews(self) -> None:
        """Request a size-appropriate image after a resize settles."""
        if self._panel_closed:
            return
        if self._preview_popup.isVisible() and self._popup_item is not None and self._popup_item.item_type == "image":
            self._render_preview_content(
                self._popup_item,
                self._popup_meta,
                self._popup_text,
                self._popup_image,
                self._popup_stack,
            )

    def _render_preview_content(
        self,
        it: ClipboardItem,
        meta_label: QLabel,
        text_widget: QTextBrowser,
        image_label: QLabel,
        stack: QStackedWidget,
    ) -> None:
        ts = it.created_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        meta_label.setText(f"{it.item_type.upper()} · {ts}")

        source_key = self._item_cache_key(it)
        loaded = self._visual_blob_cache.get(source_key)
        if loaded is not None:
            self._visual_blob_cache.move_to_end(source_key)
            it = loaded

        if it.item_type == "image":
            self._render_image_preview(it, source_key, image_label, stack)
            return

        # Keep rich-text preview behavior unchanged; the application callback
        # is non-blocking for lazy records and the retry arrives via notify.
        if it.item_type in ("html", "rtf") and it.needs_blob_load:
            it = self._ensure_blobs(it)

        self._popup_image_data = None
        self._popup_image_key = None
        self._popup_image.clear()

        if it.item_type == "html":
            html = _html_fragment_from_clipboard(it.raw_bytes or b"")
            text = _html_to_plain(html or (it.text or ""), max_len=12000)
            text_widget.setPlainText(text or "(HTML 内容为空)")
            stack.setCurrentWidget(text_widget)
            return

        if it.item_type == "rtf":
            text = _rtf_to_plain(it.raw_bytes or b"", max_len=12000) or (it.text or "")
            text_widget.setPlainText(text)
            stack.setCurrentWidget(text_widget)
            return

        if it.item_type == "files":
            paths = it.file_paths or ()
            if paths:
                text_widget.setPlainText("\n".join(paths[:80]) + ("…\n" if len(paths) > 80 else ""))
            else:
                text_widget.setPlainText("（空文件列表）")
            stack.setCurrentWidget(text_widget)
            return

        text = it.text or ""
        if len(text) > 12000 and self._tabs.currentIndex() != PROMPTS:
            text = text[:12000] + "\n…"
        text_widget.setPlainText(text)
        stack.setCurrentWidget(text_widget)

    def _render_image_preview(self, it: ClipboardItem, source_key: tuple, image_label: QLabel, stack: QStackedWidget) -> None:
        if it.needs_blob_load:
            self._schedule_visual_blob_load(it)
            self._popup_image_data = None
            self._popup_image_key = None
            message = "图片预览不可用" if self._blob_load_failed(it) else "正在加载图片…"
            self._set_image_waiting(image_label, stack, message)
            return
        if not it.raw_bytes:
            self._popup_image_data = None
            self._popup_image_key = None
            self._set_image_waiting(image_label, stack, "图片预览不可用")
            return
        width, height = self._image_target_size(stack, False)
        key = _ImageDecodeQueue.make_key(source_key, "popup", width, height, self._image_dpr(stack))
        self._popup_image_key = key
        pixmap = self._image_decode.request(key, it.raw_bytes, width, height, self._image_dpr(stack))
        self._popup_image_data = pixmap
        if pixmap is None:
            self._set_image_waiting(image_label, stack, "正在生成图片预览…")
        else:
            image_label.clear()
            image_label.setPixmap(pixmap)
            stack.setCurrentWidget(image_label)

    def _position_preview_popup(self) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        width, height = self._preview_popup.width(), self._preview_popup.height()
        geometry = self.frameGeometry()
        if geometry.right() + 12 + width <= area.right() + 1:
            x, y = geometry.right() + 12, geometry.top()
        elif geometry.left() - 12 - width >= area.left():
            x, y = geometry.left() - 12 - width, geometry.top()
        elif geometry.bottom() + 12 + height <= area.bottom() + 1:
            x, y = geometry.left(), geometry.bottom() + 12
        else:
            x, y = geometry.left(), geometry.top() - height - 12
        x = max(area.left(), min(x, area.right() + 1 - width))
        y = max(area.top(), min(y, area.bottom() + 1 - height))
        self._preview_popup.move(x, y)

    def _show_preview_popup(self, item: ClipboardItem, force: bool = False) -> None:
        if not force and self._preview_popup.isVisible() and self._popup_item is item and not item.needs_blob_load:
            return
        self._popup_item = item
        area = (self.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        width = min(520 if item.item_type == "image" else 440, area.width())
        height = min(380 if item.item_type == "image" else 260, area.height())
        self._preview_popup.resize(width, height)
        self._render_preview_content(item, self._popup_meta, self._popup_text, self._popup_image, self._popup_stack)
        self._popup_title.setText("预览")
        if self._tabs.currentIndex() == PROMPTS:
            prompt = next((p for p in self._prompt_filtered if p.item is item), None)
            if prompt:
                self._popup_title.setText(self._popup_title.fontMetrics().elidedText(prompt.title, Qt.ElideRight, width - 175))
                self._popup_meta.setText(f"提示词 · {len(item.text or ''):,} 字")
        self._position_preview_popup()
        self._preview_popup.show()

    def _hide_preview_popup(self) -> None:
        self._preview_popup.hide()
        self._popup_image_key = None
        self._popup_item = None
        self._preview_hover = False

    def _close_preview(self) -> None:
        self._preview_open = False
        self._hide_preview_popup()
        self._btn_preview_mode.setText("预览")

    def _toggle_preview(self) -> None:
        if self._preview_open:
            self._close_preview()
            return
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._apply_filter()
        if self._item_at_current_row() is not None:
            self._preview_open = True
            self._preview_hover = False
            self._btn_preview_mode.setText("关闭预览")
            self._update_preview()

    def _preview_at_position(self, widget: QListWidget, position: QPoint) -> None:
        if self._preview_open or widget._drag_starting:
            return
        row = widget.itemAt(position)
        if row is not None:
            self._show_preview_popup(row.data(ROLE_ITEM))
            self._preview_hover = True
        elif self._preview_hover:
            self._hide_preview_popup()

    def _sync_more_types(self) -> None:
        self._btn_more_types.setChecked(self._active_category != "all")
        self._btn_more_types.setText(self._type_labels[self._active_category])
        for key, action in self._type_actions.items():
            action.setChecked(key == self._active_category)

    def _get_filtered_item(self, row: int) -> ClipboardItem | None:
        item = self._list_all.item(row)
        if item is None:
            return None
        return item.data(ROLE_ITEM)

    def _get_fav_filtered_item(self, row: int) -> ClipboardItem | None:
        item = self._list_fav.item(row)
        if item is None:
            return None
        return item.data(ROLE_ITEM)

    def _activate_current(self, paste_override: bool | None = None) -> None:
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._apply_filter()
        w = self._current_list()
        row = w.currentRow()
        if row < 0:
            return
        it = self._item_at_current_row()
        if it is None:
            return
        should_hide = self._on_activate(it, paste_override)
        if should_hide is not False:
            self.hide()

    def _selected_history_items(self) -> list[ClipboardItem]:
        result: list[ClipboardItem] = []
        for widget_item in self._list_all.selectedItems():
            item = widget_item.data(ROLE_ITEM)
            if isinstance(item, ClipboardItem):
                result.append(item)
        return result

    def _delete_selected_history(self) -> None:
        if self._delete_items is None or self._tabs.currentIndex() != HISTORY:
            return
        items = self._selected_history_items()
        if not items:
            current = self._item_at_current_row()
            items = [current] if current is not None else []
        if not items:
            return
        reply = QMessageBox.question(
            self,
            "删除历史记录",
            f"确定删除选中的 {len(items)} 条历史记录吗？收藏和提示词不受影响。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        ok, msg = self._delete_items(items)
        if not ok:
            QMessageBox.warning(self, "删除失败", msg or "历史记录删除失败")

    def _current_list(self) -> QListWidget:
        return self._lists[self._tabs.currentIndex()]

    def _delete_current(self) -> None:
        if self._tabs.currentIndex() == PROMPTS:
            self._delete_prompt()
        elif self._tabs.currentIndex() == FAVORITES:
            self._remove_selected_favorites()
        else:
            self._delete_selected_history()

    def _current_prompt(self) -> Prompt | None:
        row = self._list_prompts.currentItem()
        return row.data(ROLE_PROMPT) if row is not None and self._tabs.currentIndex() == PROMPTS else None

    @staticmethod
    def _can_save_prompt(item: ClipboardItem | None) -> bool:
        return bool(item and item.item_type in ("text", "html", "rtf") and item.text and item.text.strip())

    def _prompt_action(self) -> None:
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._apply_filter()
        if self._tabs.currentIndex() == PROMPTS:
            prompt = self._current_prompt()
            if prompt:
                self._open_prompt(original=prompt)
        else:
            item = self._item_at_current_row()
            if self._can_save_prompt(item):
                self._open_prompt(body=item.text or "")

    def _open_prompt(self, *, original: Prompt | None = None, body: str = "") -> None:
        if self._prompts.error:
            QMessageBox.warning(self, "无法保存提示词", self._prompts.error)
            return
        self._close_preview()
        selected = self._categories.current if self._tabs.currentIndex() == PROMPTS else ""
        dlg = PromptDialog(self._prompts, self, original=original, body=body, category=selected)
        try:
            if dlg.exec() != QDialog.Accepted or dlg.saved is None:
                return
            saved = dlg.saved
        finally:
            dlg.deleteLater()
            self._resume_after_dialog()
        self._categories.select(saved.category if selected else "")
        if not saved.matches(self._search.text().strip().lower()):
            self._search.clear()
        self._filter_timer.stop()
        self._show_filtered_tab(PROMPTS)
        self._reveal_prompt(saved.id)

    def _resume_after_dialog(self) -> None:
        # Closing a tool dialog can leave Qt without a focused window for one event turn.
        if self.isVisible():
            self._auto_hide_timer.stop()
            self.activateWindow()

    def _reveal_prompt(self, prompt_id: str) -> None:
        for index, prompt in enumerate(self._prompt_filtered):
            if prompt.id == prompt_id:
                page, row = divmod(index, self._PAGE_SIZE)
                if self._pages[PROMPTS] != page:
                    self._pages[PROMPTS] = page
                    self._refresh_lists(preserve_selection=False)
                self._list_prompts.setCurrentRow(row)
                self._list_prompts.scrollToItem(self._list_prompts.currentItem())
                self._list_prompts.setFocus()
                return

    def _pin_prompt(self) -> None:
        prompt = self._current_prompt()
        if not prompt:
            return
        try:
            self._prompts.toggle_pin(prompt)
        except OSError as exc:
            QMessageBox.warning(self, "置顶状态未保存", str(exc))
            return
        self._apply_filter()
        self._reveal_prompt(prompt.id)

    def _delete_prompt(self) -> None:
        prompt = self._current_prompt()
        if not prompt:
            return
        response = QMessageBox.question(
            self, "删除提示词", f"确定删除「{prompt.title}」吗？历史和收藏不受影响。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        self._resume_after_dialog()
        if response != QMessageBox.Yes:
            return
        try:
            self._prompts.delete(prompt)
        except OSError as exc:
            QMessageBox.warning(self, "提示词未删除", str(exc))
            return
        self._apply_filter()
        if not self._list_prompts.count():
            self._search.setFocus()

    def _item_at_current_row(self) -> ClipboardItem | None:
        current_item = self._current_list().currentItem()
        if current_item is None:
            return None
        return current_item.data(ROLE_ITEM)

    def _fav_id_at_current_row(self) -> str | None:
        if self._tabs.currentIndex() != FAVORITES:
            return None
        current_item = self._list_fav.currentItem()
        if current_item is None:
            return None
        return current_item.data(ROLE_FAV_ID)

    def _toggle_current_favorite(self) -> None:
        if self._tabs.currentIndex() == PROMPTS:
            self._pin_prompt()
            return
        it = self._item_at_current_row()
        if it is None:
            return
        self._toggle_item_favorite(it)

    def _toggle_item_favorite(self, item: ClipboardItem) -> None:
        if self._toggle_favorite is None:
            return
        ok, msg = self._toggle_favorite(item)
        if not ok:
            QMessageBox.warning(self, "收藏失败", msg or "收藏状态更新失败")
            return
        if ok and self._get_favorites is not None:
            try:
                self._favorites = self._get_favorites()
                self._fav_id_set = {fid for fid, _ in self._favorites}
                self._data_version += 1
            except Exception:
                pass
        self._apply_filter()

    def _remove_current_favorite(self) -> None:
        self._remove_selected_favorites()

    def _selected_favorite_ids(self) -> list[str]:
        selected: list[str] = []
        for widget_item in self._list_fav.selectedItems():
            fav_id = widget_item.data(ROLE_FAV_ID)
            if isinstance(fav_id, str):
                selected.append(fav_id)
        if selected:
            return selected
        current = self._fav_id_at_current_row()
        return [current] if current else []

    def _confirm_and_remove_favorites(self, fav_ids: list[str]) -> bool:
        if not fav_ids:
            return False
        count = len(fav_ids)
        reply = QMessageBox.question(
            self,
            "移出收藏",
            f"确定将所选 {count} 条内容移出收藏夹吗？\n\n历史记录中的相同内容不会被删除。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return False
        if self._remove_favorites is not None:
            ok, msg = self._remove_favorites(fav_ids)
        elif self._remove_favorite is not None:
            results = [self._remove_favorite(fid) for fid in fav_ids]
            ok = all(result[0] for result in results)
            msg = next((result[1] for result in results if not result[0]), None)
        else:
            return False
        if not ok:
            QMessageBox.warning(self, "移出失败", msg or "收藏内容更新失败")
            return False
        if self._get_favorites is not None:
            try:
                self._favorites = self._get_favorites()
                self._fav_id_set = {fid for fid, _ in self._favorites}
                self._data_version += 1
            except Exception:
                pass
        self._apply_filter()
        return True

    def _remove_selected_favorites(self) -> None:
        self._confirm_and_remove_favorites(self._selected_favorite_ids())

    def _move_selected_favorites_to_top(self) -> None:
        if self._tabs.currentIndex() != FAVORITES or self._reorder_favorites is None:
            return
        if (self._search.text() or "").strip() or self._active_category != "all":
            return
        selected_ids = set(self._selected_favorite_ids())
        if not selected_ids:
            return
        current_ids = [fav_id for fav_id, _ in self._favorites]
        ordered_selected = [fav_id for fav_id in current_ids if fav_id in selected_ids]
        new_order = ordered_selected + [fav_id for fav_id in current_ids if fav_id not in selected_ids]
        if new_order == current_ids:
            return
        ok, msg = self._reorder_favorites(new_order)
        if not ok:
            QMessageBox.warning(self, "置顶失败", msg or "收藏排序更新失败")
            return
        if self._get_favorites is not None:
            try:
                self._favorites = self._get_favorites()
                self._fav_id_set = {fid for fid, _ in self._favorites}
                self._data_version += 1
            except Exception:
                pass
        self._pages[FAVORITES] = 0
        self._apply_filter()
        self._list_fav.clearSelection()
        for row in range(min(len(ordered_selected), self._list_fav.count())):
            self._list_fav.item(row).setSelected(True)
        if ordered_selected:
            self._list_fav.setCurrentRow(0, QItemSelectionModel.NoUpdate)

    def _move_favorite(self, delta: int) -> None:
        if self._tabs.currentIndex() != FAVORITES or self._reorder_favorites is None:
            return
        if (self._search.text() or "").strip() or self._active_category != "all":
            return
        row = self._list_fav.currentRow()
        if row < 0:
            return
        global_row = self._pages[FAVORITES] * self._PAGE_SIZE + row
        if global_row < 0 or global_row >= len(self._favorites):
            return
        target = global_row + delta
        if target < 0 or target >= len(self._favorites):
            return
        ids = [fid for fid, _ in self._favorites]
        ids[global_row], ids[target] = ids[target], ids[global_row]
        self._reorder_favorites(ids)
        if self._get_favorites is not None:
            try:
                self._favorites = self._get_favorites()
                self._fav_id_set = {fid for fid, _ in self._favorites}
                self._data_version += 1
            except Exception:
                pass
        self._pages[FAVORITES] = target // self._PAGE_SIZE
        self._apply_filter()
        self._tabs.setCurrentIndex(FAVORITES)
        self._list_fav.setCurrentRow(target % self._PAGE_SIZE)

    def _can_reorder_favorites(self) -> bool:
        return (
            self._reorder_favorites is not None
            and not (self._search.text() or "").strip()
            and self._active_category == "all"
        )

    def _on_fav_reorder_drop(self, src_id: str, anchor_id: str, after: bool) -> None:
        if not self._can_reorder_favorites():
            return
        full_ids = [fav_id for fav_id, _ in self._favorites]
        if src_id not in full_ids or anchor_id not in full_ids or anchor_id == src_id:
            return
        rest = [fav_id for fav_id in full_ids if fav_id != src_id]
        anchor_index = rest.index(anchor_id)
        rest.insert(anchor_index + 1 if after else anchor_index, src_id)
        if rest == full_ids:
            return
        ok, msg = self._reorder_favorites(rest)
        if not ok:
            QMessageBox.warning(self, "排序失败", msg or "收藏排序更新失败")
            return
        if self._get_favorites is not None:
            try:
                self._favorites = self._get_favorites()
                self._fav_id_set = {fid for fid, _ in self._favorites}
                self._data_version += 1
            except Exception:
                pass
        self._apply_filter()
        for row_index, (fav_id, _) in enumerate(self._fav_filtered):
            if fav_id == src_id:
                self._pages[FAVORITES] = row_index // self._PAGE_SIZE
                self._apply_filter()
                self._list_fav.setCurrentRow(row_index % self._PAGE_SIZE)
                break

    def _show_filtered_tab(self, index: int, reset_selection: bool = False) -> None:
        with QSignalBlocker(self._tabs):
            self._tabs.setCurrentIndex(index)
        self._navigation.setCurrentIndex(index)
        self._sync_tab_controls()
        self._apply_filter(reset_selection=reset_selection)

    def _on_tab_changed(self, index: int) -> None:
        if index in (HISTORY, FAVORITES):
            self._last_clipboard_tab = index
        self._sync_tab_controls()
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._apply_filter()
        else:
            self._refresh_lists()

    def _fav_id_for_item(self, it: ClipboardItem, fav_ids: set[str]) -> str | None:
        fid = None
        if it is None:
            return None
        try:
            fid = item_fingerprint(it)
        except Exception:
            fid = None
        return fid if fid in fav_ids else None

    def _notify_share_received(self, paths: list[str]) -> bool:
        if not paths or self._on_share_received is None:
            return False
        try:
            result = self._on_share_received(paths)
            return result is not False
        except Exception:
            return False

    def _update_share_prefs(
        self,
        device_name: str,
        network_address: str,
        device_host: str | None = None,
    ) -> None:
        device_name = (device_name or "").strip()
        network_address = (network_address or "").strip()
        new_host = self._share_device_host if device_host is None else (device_host or "").strip()
        if not device_name:
            new_host = ""
        changed = (
            device_name != self._share_device_name
            or new_host != self._share_device_host
            or network_address != self._share_network_address
        )
        self._share_device_name = device_name
        self._share_device_host = new_host
        self._share_network_address = network_address
        self._sync_send_button()
        if changed and self._on_share_prefs_changed is not None:
            try:
                self._on_share_prefs_changed(device_name, network_address, new_host)
            except TypeError:
                self._on_share_prefs_changed(device_name, network_address)
            except Exception:
                pass

    def _sync_send_button(self) -> None:
        pref = self._share_device_name
        compact = self.width() < 560
        if pref and not compact:
            short = pref if len(pref) <= 12 else pref[:11].rstrip() + "…"
            self._btn_send.setText(f"发给 {short}")
        else:
            self._btn_send.setText("发送")
        if pref:
            tip = f"一键用小米互传发给 {pref}（Alt+S）；右键可选择其他设备"
            self._btn_send.setToolTip(tip)
            self._btn_send.setAccessibleName(f"一键发给 {pref}")
            self._btn_batch_send.setToolTip(f"一键将所选内容发给 {pref}")
        else:
            self._btn_send.setToolTip("用小米互传发送所选内容（Alt+S），手机也可向本机发送")
            self._btn_send.setAccessibleName("用小米互传发送所选内容")
            self._btn_batch_send.setToolTip("用小米互传发送所选内容")

    def _show_send_button_menu(self, pos) -> None:
        menu = QMenu(self._btn_send)
        if self._share_device_name:
            menu.addAction(
                f"一键发给 {self._share_device_name}",
                lambda: self._open_share(True, quick=True),
            )
            menu.addAction(
                "选择其他设备发送…",
                lambda: self._open_share(True, quick=False),
            )
            menu.addSeparator()
            menu.addAction(
                "忘记常用设备",
                lambda: self._update_share_prefs("", self._share_network_address),
            )
        else:
            menu.addAction("用小米互传发送…", lambda: self._open_share(True, quick=False))
        menu.addAction("打开小米互传（接收 / 发文件）", lambda: self._open_share(False))
        menu.exec(self._btn_send.mapToGlobal(pos))
        menu.deleteLater()

    def _open_share(self, selected: bool = False, *, quick: bool = False, pick_on_open: bool = False) -> None:
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            self._apply_filter()
        items: list[ClipboardItem] = []
        if selected:
            widget = self._current_list()
            rows = sorted(widget.selectedItems(), key=widget.row)
            if not rows and widget.currentItem() is not None:
                rows = [widget.currentItem()]
            items = [row.data(ROLE_ITEM) for row in rows]
            if not items or any(item is None for item in items):
                return
        self._open_share_items(items, quick=quick, pick_on_open=pick_on_open)

    def _open_share_items(
        self,
        items: list[ClipboardItem],
        *,
        quick: bool = False,
        pick_on_open: bool = False,
    ) -> None:
        quick_target = self._share_device_name if (quick and items and self._share_device_name) else ""
        existing = self._share_dialog
        if existing is not None and not existing.pending:
            if existing.phase in ("idle", "sent", "saved", "error"):
                if items:
                    existing._cancel_auto_close()
                    existing.items = list(items)
                    existing.quick_target = quick_target
                    existing._auto_sent = False
                    existing._refresh()
                elif pick_on_open:
                    QTimer.singleShot(0, existing._pick)
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return
        if existing is not None:
            return
        try:
            from .ui_mishare import ShareDialog
        except ImportError:
            QMessageBox.warning(self, "小米互传", "互传组件未安装，请更新应用或安装 requirements.txt 中的依赖。")
            return
        self._close_preview()
        dialog = ShareDialog(self, items, quick_target=quick_target, pick_on_open=pick_on_open)
        self._share_dialog = dialog
        dialog.finished.connect(self._share_finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _share_finished(self):
        self._share_dialog = None
        self._resume_after_dialog()

    def _show_context_menu(self, widget: QListWidget, pos) -> None:
        it = widget.itemAt(pos)
        if it is None:
            return
        row = widget.row(it)
        if row >= 0:
            if it.isSelected():
                widget.setCurrentItem(it, QItemSelectionModel.NoUpdate)
            else:
                widget.setCurrentItem(it, QItemSelectionModel.ClearAndSelect)
        item_obj: ClipboardItem | None = it.data(ROLE_ITEM)
        if item_obj is None:
            return
        menu = QMenu(widget)
        if widget is self._list_prompts:
            prompt = it.data(ROLE_PROMPT)
            menu.addAction("仅复制正文", lambda: self._activate_current(False))
            if self._share_device_name:
                menu.addAction(f"一键发给 {self._share_device_name}", lambda: self._open_share(True, quick=True))
                menu.addAction("用小米互传发送（选设备）…", lambda: self._open_share(True, quick=False))
            else:
                menu.addAction("用小米互传发送…", lambda: self._open_share(True, quick=False))
            menu.addAction("编辑提示词…", self._prompt_action)
            menu.addAction("取消置顶" if prompt.pinned else "置顶", self._pin_prompt)
            menu.addSeparator()
            menu.addAction("删除提示词…", self._delete_prompt)
            menu.exec(widget.viewport().mapToGlobal(pos))
            menu.deleteLater()
            return
        act_fav = None
        if widget is self._list_all:
            act_fav = menu.addAction("取消收藏" if bool(it.data(ROLE_IS_FAVORITE)) else "收藏")
        act_edit = None
        if item_obj.item_type == "text":
            act_edit = menu.addAction("编辑文本")
        if self._can_save_prompt(item_obj):
            menu.addAction("存为提示词…", self._prompt_action)
        if self._share_device_name:
            menu.addAction(f"一键发给 {self._share_device_name}", lambda: self._open_share(True, quick=True))
            menu.addAction("用小米互传发送（选设备）…", lambda: self._open_share(True, quick=False))
        else:
            menu.addAction("用小米互传发送…", lambda: self._open_share(True, quick=False))
        act_del = None
        act_del_history = None
        act_up = None
        act_down = None
        act_top = None
        if widget is self._list_fav:
            selected_count = len(self._selected_favorite_ids())
            act_del = menu.addAction(f"移出收藏（{selected_count} 项）")
            menu.addSeparator()
            can_reorder = (
                self._reorder_favorites is not None
                and not (self._search.text() or "").strip()
                and self._active_category == "all"
            )
            act_top = menu.addAction("置顶")
            act_up = menu.addAction("上移")
            act_down = menu.addAction("下移")
            for act in (act_top, act_up, act_down):
                act.setEnabled(can_reorder)
                if not can_reorder:
                    act.setToolTip("清除搜索和类型筛选后可调整排序")
        else:
            act_del_history = menu.addAction("删除历史记录")
        chosen = menu.exec(widget.mapToGlobal(pos))
        menu.deleteLater()
        if act_fav is not None and chosen == act_fav:
            self._toggle_current_favorite()
        elif act_edit is not None and chosen == act_edit:
            self._edit_current_text()
        elif act_del is not None and chosen == act_del:
            self._remove_selected_favorites()
        elif act_del_history is not None and chosen == act_del_history:
            self._delete_selected_history()
        elif act_top is not None and chosen == act_top:
            self._move_selected_favorites_to_top()
        elif act_up is not None and chosen == act_up:
            self._move_favorite(-1)
        elif act_down is not None and chosen == act_down:
            self._move_favorite(1)

    def _edit_current_text(self) -> None:
        if self._edit_item is None:
            return
        it = self._item_at_current_row()
        if it is None or it.item_type != "text":
            return

        from_favorites = self._tabs.currentIndex() == FAVORITES
        old_text = it.text or ""
        new_text = self._open_text_edit_dialog(old_text)
        if new_text is None or new_text == old_text:
            return

        updated = replace(
            it,
            text=new_text,
            _fingerprint=None,
            _raw_hash=None,
            _image_hash=None,
            _search_index=None,
            _display_type=None,
        ).prepared()
        ok, msg = self._edit_item(it, updated, from_favorites)
        if not ok:
            QMessageBox.warning(self, "编辑失败", msg or "内容更新失败")

    def _open_text_edit_dialog(self, initial_text: str) -> str | None:
        dlg = QDialog(self)
        dlg.setWindowTitle("编辑文本")
        dlg.setWindowFlags(Qt.Tool | Qt.WindowStaysOnTopHint)
        dlg.resize(460, 280)

        editor = QPlainTextEdit(dlg)
        editor.setPlainText(initial_text)

        btn_ok = QPushButton("确定", dlg)
        btn_cancel = QPushButton("取消", dlg)
        btn_ok.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_row.addWidget(btn_ok)
        btn_row.addWidget(btn_cancel)

        root = QVBoxLayout(dlg)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)
        root.addWidget(editor)
        root.addLayout(btn_row)

        dlg.setStyleSheet(dialog_styles(self._theme_mode))
        btn_ok.setObjectName("settingsBtnPrimary")

        editor.selectAll()
        editor.setFocus()
        if dlg.exec() != QDialog.Accepted:
            dlg.deleteLater()
            return None
        text = editor.toPlainText()
        dlg.deleteLater()
        return text

    def _sync_status(self) -> None:
        self._status.setText("已暂停" if self._paused else "正在记录")
        label = "继续记录剪贴板" if self._paused else "暂停记录剪贴板"
        self._btn_pause.setToolTip(label)
        self._btn_pause.setAccessibleName(label)
        self._btn_pause.setIcon(control_icon("play" if self._paused else "pause", self._colors["muted"]))
        if self._last_paused_styled != self._paused:
            self._last_paused_styled = self._paused
            for widget in (self._status, self._status_dot):
                widget.setProperty("paused", self._paused)
                widget.style().unpolish(widget)
                widget.style().polish(widget)

    def _sync_search_key(self) -> None:
        self._search_key.move(self._search.width() - 61, (self._search.height() - 23) // 2)
        self._search_key.setVisible(not self._search.text() and self._search.width() > 325)

    def _sync_tab_labels(self) -> None:
        counts = self._tab_counts()
        narrow = self.width() < 510
        state = (counts, narrow)
        if state == self._last_tab_label_state:
            return
        self._last_tab_label_state = state
        for index, name in enumerate(TAB_NAMES):
            full = f"{name}  {counts[index]}"
            label = self._count_labels[index]
            label.setText(str(counts[index]))
            size = max(21, label.fontMetrics().horizontalAdvance(label.text()) + 12) + 10
            if narrow:
                if self._navigation.tabButton(index, QTabBar.RightSide) is not None:
                    self._navigation.setTabButton(index, QTabBar.RightSide, None)
                    label.hide()
            elif self._navigation.tabButton(index, QTabBar.RightSide) is None or label.width() != size:
                label.setFixedSize(size, 20)
                self._navigation.setTabButton(index, QTabBar.RightSide, label)
            self._tabs.setTabText(index, full)
            self._navigation.setAccessibleTabName(index, full)
            self._navigation.setTabToolTip(index, f"{name} · {counts[index]} 条    Ctrl+{index + 1}")

    def _sync_compact_layout(self) -> None:
        compact = self.width() < 510
        self._sync_tab_labels()
        self._keyboard_hint.setVisible(self.width() >= 630)
        self._btn_share.setToolButtonStyle(Qt.ToolButtonIconOnly if compact else Qt.ToolButtonTextBesideIcon)
        for button in (self._btn_prompt, self._btn_send, self._btn_preview_mode):
            button.setToolButtonStyle(Qt.ToolButtonTextOnly if compact else Qt.ToolButtonTextBesideIcon)
        if self.width() < 440:
            self._btn_send.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self._categories.manage.setToolButtonStyle(Qt.ToolButtonIconOnly if compact else Qt.ToolButtonTextBesideIcon)
        self._btn_new_prompt.setText("新建" if compact else "新建提示词")
        self._btn_new_prompt.setAccessibleName("新建提示词")
        self._sync_send_button()
        self._sync_search_key()

    def _sync_tab_controls(self) -> None:
        tab = self._tabs.currentIndex()
        prompts = tab == PROMPTS
        self._btn_more_types.setVisible(not prompts)
        self._btn_new_prompt.setVisible(prompts)
        self._categories.setVisible(prompts)
        self._act_favorite.setVisible(not prompts)
        self._act_edit.setVisible(not prompts)
        self._act_clear.setVisible(not prompts and self._on_clear is not None)
        self._act_pin.setVisible(prompts)
        self._act_delete_prompt.setVisible(prompts)
        self._btn_prompt.setText("编辑" if prompts else "存为提示词")
        self._act_prompt.setText("编辑提示词…  F2" if prompts else "存为提示词…")
        self._btn_prompt.setToolTip("编辑提示词  F2" if prompts else "将所选文字另存为提示词")
        self._btn_prompt.setIcon(control_icon("edit" if prompts else "prompt", self._colors["accent"]))
        active_changed = self._last_active_tab_styled != tab
        self._last_active_tab_styled = tab
        for index, kind in enumerate(("history", "star", "prompt")):
            color = self._colors["accent" if index == tab else "muted"]
            self._navigation.setTabIcon(index, control_icon(kind, color))
            if active_changed:
                count = self._count_labels[index]
                count.setProperty("active", index == tab)
                count.style().unpolish(count)
                count.style().polish(count)
        self._search.setPlaceholderText(("搜索复制过的内容", "搜索收藏", "搜索标题、正文或分类")[tab])
        self._search.setAccessibleName(self._search.placeholderText())
        self.set_auto_paste(self._auto_paste)

    def set_trim_text_edges(self, enabled: bool) -> None:
        for widget in self._lists:
            widget.trim_text_edges = enabled

    def set_auto_paste(self, enabled: bool) -> None:
        self._auto_paste = bool(enabled)
        text = "复制提示词" if self._tabs.currentIndex() == PROMPTS else "复制内容"
        self._btn_activate.setText("粘贴到原窗口" if enabled else text)
        self._btn_activate.setToolTip("Enter 或双击使用，Ctrl+Enter 始终仅复制")

    def set_theme(self, mode: str) -> None:
        self._theme_mode = mode
        colors = theme_colors(mode)
        if self._applied_palette == colors:
            return
        self._applied_palette = colors
        self._colors = colors
        self._last_paused_styled = None
        self._last_active_tab_styled = None
        self._apply_styles()
        dpr = self.devicePixelRatioF()
        self._logo.setPixmap(app_logo(30, dpr))
        self._search_icon.setPixmap(type_icon("search", colors["muted"], 19, dpr))
        self._btn_activate.setIcon(control_icon("enter", colors["accent_text"]))
        self._btn_share.setIcon(control_icon("share", colors["accent"]))
        self._btn_send.setIcon(control_icon("send", colors["accent"]))
        self._btn_batch_send.setIcon(control_icon("send", colors["accent"]))
        self._btn_new_prompt.setIcon(control_icon("plus", colors["accent"]))
        self._btn_activate.setIconSize(QSize(17, 17))
        for control, kind in (
            (self._btn_close, "close"), (self._btn_settings, "settings"), (self._btn_more, "more"),
            (self._btn_more_types, "filter"), (self._btn_preview_mode, "eye"), (self._categories.manage, "category"),
            (self._btn_prev_page, "left"), (self._btn_next_page, "right"), (self._popup_close, "close"),
        ):
            control.setIcon(control_icon(kind, colors["muted"]))
        for widget in self._lists:
            widget.itemDelegate().set_colors(colors)
            widget.viewport().update()
            if widget._drop_line is not None:
                widget._drop_line.setStyleSheet(f"background: {colors['accent']};")
        self._sync_status()
        self._sync_tab_controls()
        self._sync_compact_layout()
        self._sync_tooltips()
        for dialog in self.findChildren(QDialog):
            dialog.setStyleSheet(dialog_styles(mode))

    def _show_help(self) -> None:
        dlg = HelpDialog(self)
        dlg.exec()
        dlg.deleteLater()

    def _sync_empty_state(self) -> None:
        tab = self._tabs.currentIndex()
        if tab == PROMPTS and self._prompts.error:
            icon, title, detail = "prompt", "提示词暂不可用", self._prompts.error
        elif self._search.text().strip() or (tab != PROMPTS and self._active_category != "all"):
            icon, title, detail = "search", "没有匹配的内容", "换个关键词，或清除筛选条件"
        elif tab == PROMPTS:
            icon = "prompt"
            title = "这个分类还没有提示词" if self._categories.current else "保存第一条提示词"
            detail = "点击上方「新建」，也可以在最近记录或收藏中选择「存为提示词」"
        elif tab == FAVORITES:
            icon, title, detail = "star", "还没有收藏", "点击记录右侧的星标，把常用内容放在这里"
        else:
            icon, title, detail = "clipboard", "还没有记录", "复制文字、图片或文件，就能在这里找到它们"
        self._empty_icon.setPixmap(type_icon(icon, self._colors["accent"], 25, self.devicePixelRatioF()))
        self._empty_title.setText(title)
        self._empty_state.setText(detail)

    def _sync_tooltips(self) -> None:
        is_fav = self._tabs.currentIndex() == FAVORITES
        current = self._item_at_current_row()
        selected_count = len(self._current_list().selectedItems())
        prompts = self._tabs.currentIndex() == PROMPTS
        prompt = self._current_prompt()
        can_save = not self._prompts.error and selected_count <= 1 and self._can_save_prompt(current)
        self._btn_prompt.setVisible(prompts or can_save)
        self._btn_prompt.setEnabled(can_save)
        self._act_prompt.setEnabled(can_save)
        self._act_pin.setEnabled(prompt is not None)
        self._act_pin.setText("取消置顶（Alt+F）" if prompt and prompt.pinned else "置顶提示词（Alt+F）")
        self._act_delete_prompt.setEnabled(prompt is not None)
        total = self._current_list().count()
        self._btn_settings.setVisible(self._on_open_settings is not None)
        self._btn_activate.setEnabled(current is not None)
        self._btn_preview_mode.setEnabled(current is not None)
        self._btn_send.setEnabled(current is not None)
        self._act_copy_only.setEnabled(current is not None)
        self._act_edit.setEnabled(current is not None and current.item_type == "text" and self._edit_item is not None)
        self._act_favorite.setEnabled(current is not None and self._toggle_favorite is not None)
        self._act_favorite.setText("取消收藏（Alt+F）" if current is not None and bool(self._current_list().currentItem().data(ROLE_IS_FAVORITE)) else "收藏所选记录（Alt+F）")
        self._selection_label.setText(f"已选 {selected_count} 项")
        self._batch_bar.setVisible(selected_count > 1)
        self._btn_top.setVisible(is_fav)
        self._btn_del_fav.setVisible(is_fav and bool(self._remove_favorites or self._remove_favorite))
        self._btn_del_history.setVisible(not (is_fav or prompts) and self._delete_items is not None)
        can_reorder = is_fav and self._reorder_favorites is not None and not self._search.text().strip() and self._active_category == "all"
        self._btn_top.setEnabled(can_reorder)
        self._btn_top.setToolTip("将所选收藏移到最前" if can_reorder else "清除搜索和类型筛选后可调整排序")
        self._tabs.setVisible(total > 0)
        self._empty.setVisible(total == 0)
        if total == 0:
            self._sync_empty_state()
        self._btn_preview_mode.setText("关闭预览" if self._preview_open else "预览")

    def _apply_styles(self) -> None:
        c = theme_colors(self._theme_mode)
        self.setStyleSheet(f"""
            QWidget {{ font-family: "Microsoft YaHei"; font-size: 14px; color: {c['text']}; }}
            #card {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 16px; }}
            QLabel {{ background: transparent; }}
            #title {{ font-size: 19px; font-weight: 600; }}
            #headerRule, #rule {{ background: {c['rule']}; border: 0; }}
            #statusDot {{ background: {c['online']}; border-radius: 3px; }}
            #statusDot[paused="true"] {{ background: {c['danger']}; }}
            #status, #pageLabel, #keyboardHint, #selectionLabel {{ color: {c['muted']}; font-size: 12px; }}
            #status[paused="true"] {{ color: {c['danger']}; }}
            #searchKey {{ background: {c['key']}; color: {c['muted']}; font-size: 12px;
                border: 1px solid {c['border']}; border-radius: 5px; }}
            QLineEdit {{ background: {c['surface_alt']}; border: 1px solid {c['border']};
                border-radius: 9px; padding: 4px 12px; selection-background-color: {c['accent']};
                placeholder-text-color: {c['muted']};
                selection-color: {c['accent_text']}; }}
            QLineEdit:focus {{ border-color: {c['accent']}; background: {c['key']}; }}
            QTabWidget::pane {{ border: 0; background: {c['surface']}; }}
            QTabWidget > QWidget {{ background: {c['surface']}; }}
            #navigation {{ background: transparent; }}
            #tabCount {{ background: {c['surface_alt']}; color: {c['muted']}; border-radius: 6px; margin-right: 10px;
                font-size: 12px; font-weight: 500; }}
            #tabCount[active="true"] {{ background: {c['selection']}; color: {c['accent']}; }}
            #navigation::tab {{ background: transparent; color: {c['muted']};
                border: 0; border-bottom: 2px solid transparent; padding: 9px 10px; }}
            #navigation::tab:selected {{ color: {c['accent']}; border-bottom-color: {c['accent']}; font-weight: 600; }}
            #navigation::tab:hover {{ background: {c['hover']}; }}
            #navigation::tab:focus {{ background: {c['selection']}; }}
            #categories {{ background: transparent; font-size: 13px; }}
            #categories::tab {{ color: {c['muted']}; padding: 5px 11px; margin-right: 5px;
                border-radius: 7px; border: 1px solid transparent; background: {c['surface_alt']}; }}
            #categories::tab:hover {{ background: {c['hover']}; border-color: {c['border']}; }}
            #categories::tab:selected {{ color: {c['accent']}; background: {c['selection']};
                border-color: {c['outline']}; font-weight: 600; }}
            #categories::tab:focus {{ border-color: {c['accent']}; }}
            #categories QToolButton {{ background: {c['surface']}; border-radius: 0; padding: 0; }}
            QToolButton, QPushButton {{ background: transparent; border: 1px solid transparent;
                border-radius: 8px; padding: 5px 9px; }}
            QToolButton:hover, QPushButton:hover {{ background: {c['hover']}; }}
            QToolButton:pressed, QPushButton:pressed {{ background: {c['selection']}; }}
            QToolButton:focus, QPushButton:focus {{ border-color: {c['accent']}; }}
            QToolButton:disabled, QPushButton:disabled {{ color: {c['disabled']}; }}
            #btnCategoryChip {{ color: {c['text']}; padding: 4px 20px 4px 10px;
                background: {c['surface_alt']}; border-color: {c['border']}; }}
            #btnCategoryChip:hover, #btnCategoryChip:focus {{ border-color: {c['accent']}; }}
            #btnIcon, #btnHeader {{ padding: 0; }}
            #btnShare {{ color: {c['accent']}; font-size: 13px; font-weight: 600; padding: 0 6px; }}
            #btnShare:hover {{ background: {c['selection']}; }}
            #btnShare:pressed {{ background: {c['outline']}; }}
            #newPrompt {{ color: {c['accent']}; background: {c['selection']}; border-color: {c['outline']};
                padding: 5px 13px; font-weight: 600; }}
            #newPrompt:hover, #newPrompt:focus {{ border-color: {c['accent']}; }}
            #newPrompt:pressed {{ background: {c['outline']}; }}
            #newPrompt:disabled {{ color: {c['disabled']}; background: {c['surface_alt']}; }}
            QToolButton#btnCategoryChip::menu-indicator {{ subcontrol-origin: padding;
                subcontrol-position: center right; right: 5px; width: 8px; height: 8px; }}
            QToolButton#btnText::menu-indicator, QToolButton#btnHeader::menu-indicator {{ image: none; width: 0; }}
            QToolButton#btnText {{ font-size: 13px; padding: 4px 7px; }}
            #btnCategoryChip:checked {{ color: {c['accent']}; background: {c['selection']}; font-weight: 600; }}
            #btnPrimary {{ background: {c['accent']}; color: {c['accent_text']}; font-weight: 600; padding: 4px 13px; }}
            #btnPrimary:hover {{ background: {c['accent_hover']}; }}
            #btnPrimary:pressed {{ background: {c['accent_pressed']}; }}
            #btnPrimary:focus {{ border: 2px solid {c['text']}; padding: 3px 12px; }}
            #btnPrimary:disabled {{ background: {c['surface_alt']}; color: {c['disabled']}; border-color: {c['border']}; }}
            #btnWinClose {{ font-size: 24px; padding: 0; }}
            #btnWinClose:hover, #btnDangerAction:hover {{ color: {c['danger']}; background: {c['danger_bg']}; }}
            #btnAction, #btnDangerAction {{ border-color: {c['border']}; }}
            QListWidget {{ border: 0; background: {c['surface']}; outline: none; }}
            QListWidget::item:selected {{ background: transparent; }}
            #emptyIcon {{ background: {c['selection']}; border-radius: 13px; }}
            #emptyTitle {{ color: {c['text']}; font-size: 16px; font-weight: 600; }}
            #emptyState {{ color: {c['muted']}; font-size: 13px; padding: 0 8px; }}
            #previewPopup {{ border: 1px solid {c['border']}; background: {c['surface']}; border-radius: 8px; }}
            #previewTitle {{ font-weight: 600; }}
            #previewMeta, #previewEmpty {{ color: {c['muted']}; font-size: 12px; }}
            #previewText {{ color: {c['text']}; background: transparent; border: 0; padding: 2px; }}
            #previewImage {{ background: {c['surface_alt']}; border-radius: 6px; }}
            QScrollBar:vertical {{ border: 0; background: transparent; width: 8px; margin: 2px; }}
            QScrollBar::handle:vertical {{ background: {c['border']}; border-radius: 3px; min-height: 26px; }}
            QScrollBar::handle:vertical:hover {{ background: {c['muted']}; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
        """)
