from __future__ import annotations

import os
from typing import Callable

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QKeySequenceEdit,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .settings import AppSettings, MAX_ITEMS_LIMIT, default_db_path
from .text_util import SHORT_TEXT_LIMIT
from .themes import THEME_NAMES, dialog_styles, theme_colors
from .ui_icons import control_icon, type_icon


ApplySettings = Callable[..., tuple[bool, str | None]]
BackupDatabase = Callable[[str], tuple[bool, str | None]]
DatabaseSummary = Callable[[str], str]


def _stored_key_sequence(value: str) -> QKeySequence:
    # Older configurations may contain ClipHist's display names for these keys.
    aliases = {"WIN": "Meta", "PAGEUP": "PgUp", "PAGEDOWN": "PgDown"}
    parts = (part.strip() for part in value.split("+"))
    return QKeySequence.fromString("+".join(aliases.get(part.upper(), part) for part in parts), QKeySequence.PortableText)


class SettingsDialog(QDialog):
    def __init__(
        self,
        settings: AppSettings,
        apply_settings: ApplySettings,
        backup_database: BackupDatabase | None = None,
        database_summary: DatabaseSummary | None = None,
        parent: QWidget | None = None,
        preview_theme: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._apply_settings = apply_settings
        self._backup_database = backup_database
        self._database_summary = database_summary
        self._preview_theme = preview_theme
        self._drag_pos: QPoint | None = None

        self.setWindowTitle("设置")
        flags = (
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            if parent is not None and parent.isVisible()
            else Qt.Dialog | Qt.FramelessWindowHint
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setProperty("frameless", True)
        self.setModal(True)

        card = QFrame(self)
        card.setObjectName("settingsCard")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(20, 37, 63, 66))
        card.setGraphicsEffect(shadow)

        # -- title bar --
        title_bar = QHBoxLayout()
        title_bar.setSpacing(10)
        self._header_icon = QLabel(card)
        self._header_icon.setObjectName("helpIcon")
        self._header_icon.setFixedSize(34, 34)
        self._header_icon.setAlignment(Qt.AlignCenter)
        title_bar.addWidget(self._header_icon)
        title_label = QLabel("设置", card)
        title_label.setObjectName("settingsTitle")
        title_bar.addWidget(title_label)
        title_bar.addStretch(1)

        self._close = btn_close = QToolButton(card)
        btn_close.setObjectName("btnWinControl")
        btn_close.setAccessibleName("关闭设置")
        btn_close.setToolTip("关闭")
        btn_close.setFixedSize(36, 36)
        btn_close.clicked.connect(self.reject)
        title_bar.addWidget(btn_close)

        # -- form --
        self._theme = QComboBox(card)
        self._theme.setAccessibleName("界面主题")
        for value, name in THEME_NAMES.items():
            self._theme.addItem(name, value)
        self._theme.setCurrentIndex(max(0, self._theme.findData(settings.theme)))
        self._theme.setToolTip("立即预览；点击保存后记住选择，取消则恢复原主题")
        self._hotkey_show = QKeySequenceEdit(card)
        self._hotkey_pause = QKeySequenceEdit(card)
        for edit in (self._hotkey_show, self._hotkey_pause):
            if hasattr(edit, "setMaximumSequenceLength"):
                edit.setMaximumSequenceLength(1)
            if hasattr(edit, "setClearButtonEnabled"):
                edit.setClearButtonEnabled(True)
        self._max_items = QSpinBox(card)
        self._persist = QCheckBox("启用 SQLite 持久化历史", card)
        self._auto_paste = QCheckBox("回车或双击时，直接粘贴到原窗口", card)
        self._trim_text_edges = QCheckBox("自动去掉文本首尾的空格和换行", card)
        self._autostart = QCheckBox("开机时自动启动 ClipHist", card)
        self._shell_menu = QCheckBox("在资源管理器文件右键菜单中添加「用小米互传发送」", card)
        self._panel_width = QSpinBox(card)
        self._panel_height = QSpinBox(card)
        self._hotkey_show.setKeySequence(_stored_key_sequence(settings.hotkey_show_panel))
        self._hotkey_pause.setKeySequence(_stored_key_sequence(settings.hotkey_toggle_pause))
        self._max_items.setRange(50, MAX_ITEMS_LIMIT)
        self._max_items.setSingleStep(50)
        self._max_items.setValue(settings.max_items)
        self._persist.setChecked(settings.persist_enabled)
        self._auto_paste.setChecked(settings.auto_paste)
        self._trim_text_edges.setChecked(settings.trim_text_edges)
        self._autostart.setChecked(settings.autostart_enabled)
        self._shell_menu.setChecked(settings.shell_context_menu)
        self._panel_width.setRange(400, 1600)
        self._panel_width.setSingleStep(20)
        self._panel_width.setValue(settings.panel_width)
        self._panel_width.setSuffix(" px")
        self._panel_height.setRange(440, 1200)
        self._panel_height.setSingleStep(20)
        self._panel_height.setValue(settings.panel_height)
        self._panel_height.setSuffix(" px")

        # -- database path --
        self._db_path = QLineEdit(card)
        self._db_path.setPlaceholderText(default_db_path())
        self._db_path.setText(settings.db_path or "")
        self._db_path.setToolTip("留空则使用默认位置：" + default_db_path())
        btn_browse = QToolButton(card)
        btn_browse.setObjectName("settingsBtn")
        btn_browse.setText("选择")
        btn_browse.setToolTip("选择数据库文件位置")
        btn_browse.setFixedHeight(30)
        btn_browse.clicked.connect(self._browse_db_path)
        btn_open_dir = QToolButton(card)
        btn_open_dir.setObjectName("settingsBtn")
        btn_open_dir.setText("打开目录")
        btn_open_dir.setToolTip("打开数据库和日志所在目录")
        btn_open_dir.setFixedHeight(30)
        btn_open_dir.clicked.connect(self._open_data_folder)
        btn_backup = QToolButton(card)
        btn_backup.setObjectName("settingsBtn")
        btn_backup.setText("备份")
        btn_backup.setToolTip("创建一致的 SQLite 数据库备份")
        btn_backup.setFixedHeight(30)
        btn_backup.clicked.connect(self._backup_db)
        db_row = QHBoxLayout()
        db_row.setContentsMargins(0, 0, 0, 0)
        db_row.setSpacing(6)
        db_row.addWidget(self._db_path, 1)
        db_row.addWidget(btn_browse)
        db_row.addWidget(btn_open_dir)
        db_row.addWidget(btn_backup)
        db_row_widget = QWidget(card)
        db_row_widget.setLayout(db_row)
        self._db_summary = QLabel("", card)
        self._db_summary.setObjectName("settingsHint")
        self._db_summary.setWordWrap(True)
        self._db_path.textChanged.connect(self._refresh_db_summary)

        self._advanced = QWidget(card)
        advanced_form = QFormLayout(self._advanced)
        advanced_form.setContentsMargins(0, 8, 0, 0)
        advanced_form.setSpacing(12)
        advanced_form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        advanced_form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        advanced_form.addRow("历史条数：", self._max_items)
        advanced_form.addRow("持久化：", self._persist)
        advanced_form.addRow("数据库文件：", db_row_widget)
        advanced_form.addRow("数据库状态：", self._db_summary)
        self._advanced.hide()

        self._btn_advanced = QToolButton(card)
        self._btn_advanced.setObjectName("settingsAdvanced")
        self._btn_advanced.setText("数据与高级设置")
        self._btn_advanced.setIconSize(QSize(16, 16))
        self._btn_advanced.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._btn_advanced.setCheckable(True)
        self._btn_advanced.setAccessibleName("展开数据与高级设置")
        self._btn_advanced.toggled.connect(self._toggle_advanced)

        # -- buttons --
        btn_reset = QPushButton("恢复默认", card)
        btn_reset.setObjectName("settingsBtn")
        btn_reset.clicked.connect(self._reset_defaults)

        btn_ok = QPushButton("保存设置", card)
        btn_ok.setObjectName("settingsBtnPrimary")
        btn_ok.clicked.connect(self._on_ok)

        btn_cancel = QPushButton("取消", card)
        btn_cancel.setObjectName("settingsBtn")
        btn_cancel.clicked.connect(self.reject)
        for button in (btn_reset, btn_ok, btn_cancel):
            button.setMinimumHeight(38)
        btn_ok.setDefault(True)

        btn_row = QHBoxLayout()
        btn_row.addWidget(btn_reset)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)

        scroll = QScrollArea(card)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget(scroll)
        content.setObjectName("settingsContent")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 2, 6, 4)
        content_layout.setSpacing(8)
        self._section_icons = []

        def section(title: str, icon: str) -> None:
            row = QHBoxLayout()
            row.setSpacing(8)
            glyph = QLabel(content)
            self._section_icons.append((glyph, icon))
            row.addWidget(glyph)
            label = QLabel(title, content)
            label.setObjectName("settingsSection")
            row.addWidget(label)
            line = QFrame(content)
            line.setObjectName("settingsRule")
            line.setFixedHeight(1)
            row.addWidget(line, 1)
            content_layout.addLayout(row)

        def fields(*pairs) -> None:
            row = QHBoxLayout()
            row.setSpacing(10)
            for text, field in pairs:
                label = QLabel(text, content)
                label.setBuddy(field)
                field.setAccessibleName(text)
                field.setMinimumHeight(36)
                row.addWidget(label)
                row.addWidget(field, 1)
            content_layout.addLayout(row)

        section("界面与窗口", "dims")
        fields(("界面主题", self._theme))
        fields(("面板宽度", self._panel_width), ("面板高度", self._panel_height))
        content_layout.addSpacing(4)
        section("快捷键", "keyboard")
        fields(("打开面板", self._hotkey_show), ("暂停记录", self._hotkey_pause))
        hint = QLabel("点击输入框后按下新的组合键。Ctrl + Enter 始终只复制。", content)
        hint.setObjectName("settingsHint")
        hint.setWordWrap(True)
        content_layout.addWidget(hint)
        content_layout.addSpacing(4)
        section("使用偏好", "settings")
        content_layout.addWidget(self._auto_paste)
        content_layout.addWidget(self._trim_text_edges)
        trim_hint = QLabel(f"复制、粘贴或拖出时生效。仅处理单行或 {SHORT_TEXT_LIMIT} 字以内的纯文本，跳过表格。", content)
        trim_hint.setObjectName("settingsHint")
        trim_hint.setWordWrap(True)
        trim_hint.setIndent(28)
        self._trim_text_edges.setAccessibleDescription(trim_hint.text())
        content_layout.addWidget(trim_hint)
        content_layout.addWidget(self._autostart)
        content_layout.addWidget(self._shell_menu)
        shell_hint = QLabel("右键选中文件即可直接发给手机（无需管理员权限；Windows 默认单次最多 15 个文件，Win11 默认菜单在「显示更多选项」中）。", content)
        shell_hint.setObjectName("settingsHint")
        shell_hint.setWordWrap(True)
        shell_hint.setIndent(28)
        self._shell_menu.setAccessibleDescription(shell_hint.text())
        content_layout.addWidget(shell_hint)
        content_layout.addWidget(self._btn_advanced, 0, Qt.AlignLeft)
        content_layout.addWidget(self._advanced)
        content_layout.addStretch(1)
        scroll.setWidget(content)

        body = QVBoxLayout(card)
        body.setContentsMargins(22, 16, 22, 20)
        body.setSpacing(14)
        body.addLayout(title_bar)
        body.addWidget(scroll, 1)
        rule = QFrame(card)
        rule.setObjectName("settingsRule")
        rule.setFixedHeight(1)
        body.addWidget(rule)
        body.addLayout(btn_row)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.addWidget(card)
        self.setLayout(root)

        self.setMinimumSize(520, 460)
        self.resize(640, 610)
        self._theme.currentIndexChanged.connect(self._on_theme_changed)
        self._apply_styles()

    def _apply_styles(self) -> None:
        mode = self._theme.currentData()
        self.setStyleSheet(dialog_styles(mode))
        colors = theme_colors(mode)
        self._header_icon.setPixmap(type_icon("settings", colors["accent"], 21, self.devicePixelRatioF()))
        self._close.setIcon(control_icon("close", colors["muted"]))
        for label, kind in self._section_icons:
            label.setPixmap(type_icon(kind, colors["icon"], 17, self.devicePixelRatioF()))
        self._btn_advanced.setIcon(control_icon("database", colors["accent"]))

    def _on_theme_changed(self, _index: int) -> None:
        self._apply_styles()
        if self._preview_theme is not None:
            self._preview_theme(self._theme.currentData())

    def _toggle_advanced(self, expanded: bool) -> None:
        self._advanced.setVisible(expanded)
        self._btn_advanced.setText("收起高级设置" if expanded else "数据与高级设置")
        self._btn_advanced.setAccessibleName("收起数据与高级设置" if expanded else "展开数据与高级设置")
        if expanded:
            self._refresh_db_summary()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        p = self.parentWidget()
        if p is not None and p.isVisible():
            area = (p.screen() or QGuiApplication.primaryScreen()).availableGeometry()
            cx = p.x() + (p.width() - self.width()) // 2
            cy = p.y() + (p.height() - self.height()) // 2
        else:
            area = (QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()).availableGeometry()
            cx = area.left() + (area.width() - self.width()) // 2
            cy = area.top() + (area.height() - self.height()) // 2
        cx = max(area.left(), min(cx, area.right() - self.width() + 1))
        cy = max(area.top(), min(cy, area.bottom() - self.height() + 1))
        self.move(cx, cy)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            if event.position().y() <= 48:
                self._drag_pos = QPoint(int(event.globalPosition().x()), int(event.globalPosition().y()))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            current = QPoint(int(event.globalPosition().x()), int(event.globalPosition().y()))
            delta = current - self._drag_pos
            self.move(self.pos() + delta)
            self._drag_pos = current
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = None
        super().mouseReleaseEvent(event)

    def _browse_db_path(self) -> None:
        current = self._db_path.text().strip() or default_db_path()
        path, _ = QFileDialog.getSaveFileName(
            self,
            "选择数据库文件",
            current,
            "SQLite 数据库 (*.sqlite3 *.db);;所有文件 (*.*)",
        )
        if path:
            self._db_path.setText(path)

    def _open_data_folder(self) -> None:
        path = self._db_path.text().strip() or default_db_path()
        folder = os.path.dirname(os.path.abspath(path))
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)  # type: ignore[attr-defined]
        except Exception as exc:
            QMessageBox.warning(self, "打开目录", f"无法打开数据目录：{exc}")

    def _refresh_db_summary(self) -> None:
        if not self._advanced.isVisible():
            return
        path = self._db_path.text().strip() or default_db_path()
        if self._database_summary is None:
            self._db_summary.setText("未提供状态信息")
            return
        try:
            self._db_summary.setText(self._database_summary(path))
        except Exception:
            self._db_summary.setText("数据库状态不可用")

    def _backup_db(self) -> None:
        if self._backup_database is None:
            QMessageBox.warning(self, "备份数据库", "当前版本未提供备份功能")
            return
        current = self._db_path.text().strip() or default_db_path()
        default_backup = os.path.splitext(current)[0] + "-backup.sqlite3"
        target, _ = QFileDialog.getSaveFileName(
            self,
            "备份数据库",
            default_backup,
            "SQLite 数据库 (*.sqlite3 *.db);;所有文件 (*.*)",
        )
        if not target:
            return
        ok, message = self._backup_database(target)
        if ok:
            QMessageBox.information(self, "备份数据库", message or "备份完成")
        else:
            QMessageBox.warning(self, "备份数据库", message or "备份失败")

    def _reset_defaults(self) -> None:
        self._theme.setCurrentIndex(self._theme.findData("system"))
        self._hotkey_show.setKeySequence(QKeySequence("Alt+C"))
        self._hotkey_pause.setKeySequence(QKeySequence("Alt+P"))
        self._max_items.setValue(1000)
        self._persist.setChecked(True)
        self._auto_paste.setChecked(False)
        self._trim_text_edges.setChecked(False)
        self._autostart.setChecked(False)
        self._shell_menu.setChecked(False)
        self._panel_width.setValue(640)
        self._panel_height.setValue(620)
        self._db_path.clear()

    def _on_ok(self) -> None:
        show_seq = self._hotkey_show.keySequence().toString(QKeySequence.PortableText).strip()
        pause_seq = self._hotkey_pause.keySequence().toString(QKeySequence.PortableText).strip()
        if show_seq == "None":
            show_seq = ""
        if pause_seq == "None":
            pause_seq = ""

        ok, msg = self._apply_settings(
            show_seq,
            pause_seq,
            int(self._max_items.value()),
            self._persist.isChecked(),
            self._auto_paste.isChecked(),
            self._autostart.isChecked(),
            int(self._panel_width.value()),
            int(self._panel_height.value()),
            self._db_path.text().strip(),
            self._theme.currentData(),
            self._trim_text_edges.isChecked(),
            self._shell_menu.isChecked(),
        )
        if not ok:
            QMessageBox.warning(self, "设置", msg or "保存失败")
            return
        if msg:
            QMessageBox.warning(self, "设置", msg)
        self.accept()
