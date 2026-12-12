from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QTabBar, QToolButton,
    QVBoxLayout, QWidget,
)

from .prompts import Prompt, PromptStore, UNCATEGORIZED
from .themes import dialog_styles, theme_colors
from .ui_icons import control_icon, type_icon


class CategoryBar(QWidget):
    """The first tab means all categories. A blank stored category is never needed."""

    changed = Signal()
    dialog_closed = Signal()

    def __init__(self, store: PromptStore, parent: QWidget) -> None:
        super().__init__(parent)
        self.store = store
        self.tabs = QTabBar(self)
        self.tabs.setObjectName("categories")
        self.tabs.setAccessibleName("提示词分类")
        self.tabs.setFocusPolicy(Qt.TabFocus)
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.ElideNone)
        self.tabs.setMinimumWidth(80)
        self.tabs.currentChanged.connect(lambda: self.changed.emit())
        self.manage = QToolButton(self)
        self.manage.setText("管理分类")
        self.manage.setAccessibleName("管理分类")
        self.manage.setObjectName("btnText")
        self.manage.setToolTip("新建分类，或重命名、删除当前分类")
        self.manage.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.manage.setIconSize(QSize(16, 16))
        self.manage.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.manage)
        menu.addAction("新建分类…", lambda: self._edit())
        self.rename_action = menu.addAction("重命名当前分类…", lambda: self._edit(self.current))
        self.delete_action = menu.addAction("删除当前分类…", self._delete)
        menu.aboutToShow.connect(self._update_menu)
        self.manage.setMenu(menu)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.manage)
        self.select("")

    @property
    def current(self) -> str:
        return self.tabs.tabData(self.tabs.currentIndex()) or ""

    def reset_filter(self) -> None:
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(0)

    def select(self, category: str) -> None:
        with QSignalBlocker(self.tabs):
            while self.tabs.count():
                self.tabs.removeTab(0)
            names = ("", *self.store.categories, UNCATEGORIZED)
            for name in names:
                label = name or "全部"
                short = label if len(label) <= 8 else label[:7] + "…"
                index = self.tabs.addTab(short.replace("&", "&&"))
                self.tabs.setTabData(index, name)
                self.tabs.setTabToolTip(index, label)
                self.tabs.setAccessibleTabName(index, label)
            self.tabs.setCurrentIndex(names.index(category) if category in names else 0)

    def _update_menu(self) -> None:
        for action in (self.rename_action, self.delete_action):
            action.setEnabled(self.current in self.store.categories)

    def _edit(self, original: str | None = None) -> None:
        dlg = QInputDialog(self)
        dlg.setWindowTitle("重命名分类" if original else "新建分类")
        dlg.setLabelText("分类名称")
        dlg.setTextValue(original or "")
        dlg.setOkButtonText("保存")
        dlg.setCancelButtonText("取消")
        dlg.setMinimumWidth(320)
        dlg.setStyleSheet(dialog_styles(self.window()._theme_mode))
        while dlg.exec() == QDialog.Accepted:
            try:
                name = self.store.save_category(dlg.textValue(), original)
            except (ValueError, OSError) as exc:
                QMessageBox.warning(self, "分类未保存", str(exc))
                continue
            self.select(name)
            self.changed.emit()
            break
        dlg.deleteLater()
        self.dialog_closed.emit()

    def _delete(self) -> None:
        name = self.current
        if name not in self.store.categories:
            return
        count = sum(p.category == name for p in self.store.entries)
        response = QMessageBox.question(
            self, "删除分类", f"删除「{name}」分类？其中的 {count} 条提示词会移到「未分类」。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        self.dialog_closed.emit()
        if response != QMessageBox.Yes:
            return
        try:
            self.store.delete_category(name)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "分类未删除", str(exc))
            return
        self.select(UNCATEGORIZED if count else "")
        self.changed.emit()


class PromptDialog(QDialog):
    def __init__(
        self, store: PromptStore, parent: QWidget, *, original: Prompt | None = None,
        body: str = "", category: str = "",
    ) -> None:
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setProperty("frameless", True)
        self.store, self.original = store, original
        self.saved: Prompt | None = None
        self.setWindowTitle("编辑提示词" if original else "新建提示词")
        self.resize(520, 472)
        self.setMinimumSize(380, 380)
        self.setSizeGripEnabled(True)
        self.setStyleSheet(dialog_styles(parent._theme_mode))
        colors = theme_colors(parent._theme_mode)
        card = QFrame(self)
        card.setObjectName("settingsCard")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(card)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 18, 22, 20)
        layout.setSpacing(10)
        header = QHBoxLayout()
        badge = QLabel(card)
        badge.setPixmap(type_icon("prompt", colors["accent"], 22, self.devicePixelRatioF()))
        header.addWidget(badge)
        heading = QLabel(self.windowTitle(), card)
        heading.setObjectName("settingsTitle")
        header.addWidget(heading, 1)
        close = QToolButton(card)
        close.setObjectName("btnWinControl")
        close.setIcon(control_icon("close", colors["muted"]))
        close.setFixedSize(32, 32)
        close.setAccessibleName("关闭")
        close.clicked.connect(self.reject)
        header.addWidget(close)
        layout.addLayout(header)

        fields = QHBoxLayout()
        fields.setSpacing(12)
        self.title = QLineEdit(original.title if original else "", card)
        self.title.setPlaceholderText("留空时取正文首行")
        self.category = QComboBox(card)
        self.category.setEditable(True)
        self.category.setInsertPolicy(QComboBox.NoInsert)
        self.category.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.category.setMinimumContentsLength(6)
        self.category.addItems([UNCATEGORIZED, *store.categories])
        self.category.setCurrentIndex(self.category.findText(original.category if original else category))
        self.category.lineEdit().setPlaceholderText("选择或输入新分类")
        self.category.setToolTip("选择已有分类，或直接输入名称新建")
        for label, field, stretch in (("标题", self.title, 3), ("分类", self.category, 2)):
            column = QVBoxLayout()
            column.setSpacing(6)
            caption = QLabel(label, card)
            caption.setBuddy(field)
            field.setAccessibleName(label)
            field.setMinimumHeight(38)
            column.addWidget(caption)
            column.addWidget(field)
            fields.addLayout(column, stretch)
        layout.addLayout(fields)
        self.body = QPlainTextEdit(card)
        self.body.setAccessibleName("提示词正文")
        self.body.setPlaceholderText("写下希望 AI 完成的任务、要求和输出格式…")
        self._source_body = original.item.text if original else body
        self.body.setPlainText(self._source_body)
        self.body.setTabChangesFocus(True)
        body_label = QLabel("提示词正文", card)
        body_label.setBuddy(self.body)
        body_header = QHBoxLayout()
        body_header.addWidget(body_label)
        body_header.addStretch(1)
        counter = QLabel(card)
        counter.setObjectName("settingsHint")

        def update_count() -> None:
            counter.setText(f"{self.body.document().characterCount() - 1:,} 字")

        self.body.textChanged.connect(update_count)
        update_count()
        body_header.addWidget(counter)
        layout.addLayout(body_header)
        layout.addWidget(self.body, 1)
        self.error = QLabel(card)
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        self.error.setTextFormat(Qt.PlainText)
        self.error.hide()
        self.body.textChanged.connect(self.error.hide)
        self.category.editTextChanged.connect(self.error.hide)
        layout.addWidget(self.error)
        footer = QHBoxLayout()
        hint = QLabel("Ctrl + Enter 保存", card)
        hint.setObjectName("settingsHint")
        footer.addWidget(hint, 1)
        self.save_button = QPushButton("保存提示词", card)
        self.save_button.setObjectName("settingsBtnPrimary")
        cancel = QPushButton("取消", card)
        for button in (cancel, self.save_button):
            button.setAutoDefault(False)
            button.setMinimumHeight(38)
            footer.addWidget(button)
        layout.addLayout(footer)
        cancel.clicked.connect(self.reject)
        self.save_button.clicked.connect(self._save)
        for key in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(key), self, activated=self._save)
        self._initial = self._values()
        (self.title if self._initial[1] else self.body).setFocus()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and event.position().y() < 62:
            self.windowHandle().startSystemMove()
        else:
            super().mousePressEvent(event)

    def _values(self) -> tuple[str, str, str]:
        return self.title.text(), self.body.toPlainText(), self.category.currentText()

    def _save(self) -> None:
        try:
            title, body, category = self._values()
            # QTextDocument normalizes line endings and non-breaking spaces.
            if body == self._initial[1]:
                body = self._source_body
            self.saved = self.store.save(title, body, category, original=self.original)
        except (OSError, ValueError) as exc:
            self.error.setText(f"未保存。{exc}")
            self.error.show()
            (self.body if not self.body.toPlainText().strip() else self.category).setFocus()
            return
        self.accept()

    def reject(self) -> None:
        if self._values() != self._initial and QMessageBox.question(
            self, "放弃修改", "提示词尚未保存，确定放弃修改吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        super().reject()
