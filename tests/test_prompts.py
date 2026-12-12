import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from cliphist.models import ClipboardItem
from cliphist.prompts import PromptStore, UNCATEGORIZED
from cliphist.ui_panel import ClipPanel, FAVORITES, HISTORY, PROMPTS
from cliphist.ui_prompts import PromptDialog


def test_prompt_library_survives_restart_category_changes_and_pin(tmp_path):
    path = tmp_path / "prompts.json"
    lib = PromptStore(path)
    body = "  第一行\n第二行\n" + "a" * 15000 + "结尾  "
    one = lib.save("", body, "学习")
    two = lib.save("写作", "检查拼写", "")
    lib.toggle_pin(one)
    lib.save_category("读书", "学习")
    lib = PromptStore(path)
    assert [p.id for p in lib.entries] == [one.id, two.id]
    assert lib.entries[0].pinned and lib.entries[0].title == "第一行"
    assert lib.entries[0].item.text == body
    assert lib.entries[0].matches("读书") and lib.entries[0].matches("结尾")
    lib.delete_category("读书")
    updated = lib.save("新标题", body, "编程", lib.entries[0])
    assert updated.pinned and updated.id == one.id
    lib.delete_category("编程")
    assert all(p.category == UNCATEGORIZED for p in PromptStore(path).entries)
    lib.delete(two)
    assert [p.id for p in PromptStore(path).entries] == [one.id]
    with pytest.raises(ValueError):
        lib.save("无正文", "  \n", "")
    with pytest.raises(ValueError):
        lib.save_category("全部")
    with pytest.raises(ValueError):
        lib.save_category("办公")


def test_storage_failure_keeps_the_old_file_and_the_previous_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "prompts.json"
    lib = PromptStore(path)
    old = lib.save("原版", "原文", "")
    previous = path.read_bytes()

    def fail(*_):
        raise PermissionError("read-only")

    monkeypatch.setattr("cliphist.prompts.os.replace", fail)
    with pytest.raises(PermissionError):
        lib.save("更新", "新正文", "新分类", old)
    assert lib.entries == (old,) and "新分类" not in lib.categories
    assert path.read_bytes() == previous and list(tmp_path.iterdir()) == [path]
    path.write_text("{broken", encoding="utf-8")
    lib = PromptStore(path)
    assert lib.error
    with pytest.raises(OSError):
        lib.save("不能覆盖", "新内容", "")
    assert path.read_text(encoding="utf-8") == "{broken"


@pytest.fixture
def panel(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    widget = ClipPanel(on_activate=lambda *_: False, prompt_store=PromptStore(tmp_path / "prompts.json"))
    monkeypatch.setattr(widget, "_foreground_pid", lambda: None)
    monkeypatch.setattr(widget, "_is_mouse_button_down", lambda: False)
    widget.resize(400, 440)
    widget._show_near_cursor()
    app.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    app.processEvents()


def test_prompt_tab_keys_search_categories_and_body_only_activation(panel, monkeypatch):
    calls = []
    monkeypatch.setattr(panel, "_on_activate", lambda item, paste: calls.append((item.text, paste)) or False)
    lib = panel._prompts
    lib.save("改写", "保持原意", "写作")
    body = "Review this code.\nFocus on bugs."
    lib.save("检查", body, "编程")
    panel._set_category("image")
    QTest.keyClick(panel._search, Qt.Key_3, Qt.ControlModifier)
    assert panel._tabs.currentIndex() == PROMPTS
    assert panel._list_prompts.count() == 2 and not panel._btn_more_types.isVisible()
    assert panel._categories.isVisible() and panel._btn_new_prompt.isVisible()
    panel._search.setText("BUGS")
    QTest.keyClick(panel._search, Qt.Key_Return, Qt.ControlModifier)
    assert panel._list_prompts.count() == 1 and calls == [(body, False)]
    panel._search.clear()
    panel._categories.tabs.setCurrentIndex(1)
    panel._search.setText("改写")
    QTest.keyClick(panel._search, Qt.Key_Return)
    assert calls[-1] == ("保持原意", None)
    panel._list_prompts.setFocus()
    QTest.keyClick(panel._list_prompts, Qt.Key_Space)
    assert panel._popup_text.toPlainText() == "保持原意"
    QTest.keyClick(panel._list_prompts, Qt.Key_Tab)
    assert panel._tabs.currentIndex() == HISTORY
    assert panel._active_category == "image" and not panel._categories.isVisible()
    QTest.keyClick(panel._search, Qt.Key_Tab, Qt.ShiftModifier)
    assert panel._tabs.currentIndex() == PROMPTS


@pytest.mark.parametrize("source", [HISTORY, FAVORITES])
def test_save_from_clip_then_edit_and_delete_only_the_prompt(panel, monkeypatch, source):
    source_item = ClipboardItem(ClipboardItem.now_utc(), "text", text="原文\n第二行").prepared()
    panel.set_data([source_item], [("f1", source_item)])
    panel._tabs.setCurrentIndex(source)
    assert panel._btn_prompt.isVisible()
    captured = []

    def save_dialog():
        dlg = QApplication.activeModalWidget()
        QApplication.processEvents()
        captured.append(dlg.body.toPlainText())
        dlg.title.setText("标题")
        dlg.category.setEditText("自定义")
        dlg.body.setPlainText("保存的正文")
        dlg.body.setFocus()
        QTest.keyClick(dlg.body, Qt.Key_Return, Qt.ControlModifier)
        if dlg.isVisible():
            dlg.done(0)

    QTimer.singleShot(0, save_dialog)
    panel._btn_prompt.click()
    QApplication.processEvents()
    assert captured == [source_item.text]
    assert panel._tabs.currentIndex() == PROMPTS
    saved = panel._current_prompt()
    assert saved.title == "标题" and saved.item.text == "保存的正文" and saved.category == "自定义"
    assert panel._prompts.path.is_file()

    def edit_dialog():
        dlg = QApplication.activeModalWidget()
        captured.append(dlg.body.toPlainText())
        dlg.body.setPlainText("再改一次")
        dlg.save_button.click()

    QTimer.singleShot(0, edit_dialog)
    QTest.keyClick(panel._list_prompts, Qt.Key_F2)
    QApplication.processEvents()
    assert captured == [source_item.text, "保存的正文"]
    assert panel._current_prompt().item.text == "再改一次"
    assert len(panel._prompts.entries) == 1 and panel._all_items == [source_item]
    panel.set_data([], [])
    assert panel._current_prompt().id == saved.id
    panel._list_prompts.setFocus()
    QTest.keyClick(panel._list_prompts, Qt.Key_F, Qt.AltModifier)
    assert panel._current_prompt().pinned
    monkeypatch.setattr(panel, "_delete_selected_history", lambda: pytest.fail("unexpected history deletion"))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    QTest.keyClick(panel._list_prompts, Qt.Key_Delete)
    assert panel._prompts.entries
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    QTest.keyClick(panel._list_prompts, Qt.Key_Delete)
    assert not panel._prompts.entries and source_item.text == "原文\n第二行"


def test_new_prompt_in_category_preserves_body_and_resets_filters_on_reopen(panel):
    panel._tabs.setCurrentIndex(PROMPTS)
    panel._categories.tabs.setCurrentIndex(2)
    panel._search.setText("old query")
    initial_categories = []

    def create_dialog():
        dlg = QApplication.activeModalWidget()
        initial_categories.append(dlg.category.currentText())
        dlg.body.setPlainText("代码审查\n请列出问题。")
        dlg.save_button.click()

    QTimer.singleShot(0, create_dialog)
    panel._btn_new_prompt.click()
    assert initial_categories == ["编程"] and panel._current_prompt().title == "代码审查"
    assert panel._categories.current == "编程" and not panel._search.text()
    panel.hide()
    panel._show_near_cursor()
    assert panel._tabs.currentIndex() == HISTORY and panel._categories.isHidden()
    panel._tabs.setCurrentIndex(PROMPTS)
    assert not panel._categories.current and panel._list_prompts.count() == 1


def test_category_menu_changes_keep_the_panel_open(panel, monkeypatch):
    panel._tabs.setCurrentIndex(PROMPTS)
    bar = panel._categories
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().setTextValue("读书"))
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().accept())
    bar.manage.menu().actions()[0].trigger()
    QApplication.processEvents()
    assert bar.current == "读书" and panel.isVisible()
    panel._prompts.save("笔记", "正文", "读书")
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().setTextValue("书评"))
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().accept())
    bar.rename_action.trigger()
    QApplication.processEvents()
    assert bar.current == "书评" and panel._current_prompt().category == "书评"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    bar.delete_action.trigger()
    assert bar.current == UNCATEGORIZED and panel._current_prompt().item.text == "正文"


def test_import_unchanged_plain_text_and_keep_editor_shortcuts_out_of_panel(panel, monkeypatch):
    activated = []
    monkeypatch.setattr(panel, "_on_activate", lambda *args: activated.append(args))
    source = "  第一行\r\n一\u00a0二\r\n"
    panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text=source).prepared()], [])

    def import_dialog():
        dlg = QApplication.activeModalWidget()
        QTest.keyClick(dlg.body, Qt.Key_Return, Qt.ControlModifier)
        if dlg.isVisible():
            dlg.save_button.click()

    QTimer.singleShot(0, import_dialog)
    panel._btn_prompt.click()
    assert not activated
    assert panel._current_prompt().item.text == source
    assert panel._current_prompt().category == UNCATEGORIZED


def test_prompt_paging_and_pin_keep_the_active_row(panel, monkeypatch):
    monkeypatch.setattr(panel, "_PAGE_SIZE", 2)
    for i in range(6):
        panel._prompts.save(f"标题{i}", f"正文{i}", "写作")
    panel._apply_filter()
    panel._tabs.setCurrentIndex(PROMPTS)
    panel._change_page(2)
    assert panel._current_prompt().title == "标题1"
    view = panel._list_prompts
    rect = view.visualItemRect(view.item(1))
    pos = rect.center()
    pos.setX(view.viewport().width() - 22)
    QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=pos)
    assert panel._current_prompt().title == "标题0" and panel._current_prompt().pinned
    assert panel._pages[PROMPTS] == 0 and view.currentRow() == 0
    panel._search.setText("无结果")
    panel._apply_filter()
    assert not panel._btn_activate.isEnabled() and panel._empty.isVisible()


def test_prompt_dialog_preserves_input_on_error(panel, monkeypatch):
    editor = PromptDialog(panel._prompts, panel)
    editor.show()
    editor._save()
    assert editor.isVisible() and editor.error.isVisible()
    editor.body.setPlainText("保留输入")
    monkeypatch.setattr(panel._prompts, "error", "只读")
    editor._save()
    assert editor.isVisible() and "只读" in editor.error.text()
    assert editor.body.toPlainText() == "保留输入"
    editor.done(0)
