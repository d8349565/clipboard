from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

win32con = pytest.importorskip("win32con")
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import QCursor, QDropEvent, QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget

import cliphist.capture as capture
import cliphist.settings as settings_module
import cliphist.win_listener as win_listener
from cliphist.favorites import FavoritesStore
from cliphist.models import ClipboardItem
from cliphist.persistence import AsyncSQLiteHistoryStore
from cliphist.qt_app import ClipHistApp
from cliphist.settings import AppSettings, load_settings
from cliphist.store import ClipboardHistory
from cliphist.ui_panel import MIME_FAV_REORDER, ClipPanel
from cliphist.ui_settings import SettingsDialog
from cliphist.win_listener import ShowPanelEvent, WM_APP_SHOW_PANEL


def test_prewarm_populates_list_without_showing_panel() -> None:
    app = QApplication.instance() or QApplication([])
    items = [
        ClipboardItem(datetime.now(timezone.utc), "text", text=f"item-{i}").prepared()
        for i in range(5)
    ]
    panel = ClipPanel(on_activate=lambda *_: None)
    try:
        panel.apply_configured_size(640, 620)
        panel.set_data(items, [])
        assert not panel.isVisible()
        assert panel._list_all.count() == 0

        panel.prewarm()
        assert not panel.isVisible()
        assert panel._list_all.count() == 5
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_startup_persistence_async_merges_live_captures_ahead_of_db(tmp_path) -> None:
    db_path = str(tmp_path / "startup.sqlite3")
    seed_store = AsyncSQLiteHistoryStore(db_path)
    now = ClipboardItem.now_utc()
    old_db = ClipboardItem(now, "text", text="from-db-old").prepared()
    dup_db = ClipboardItem(now, "text", text="dup-content").prepared()
    try:
        seed_store.call("insert", old_db)
        seed_store.call("insert", dup_db)
    finally:
        seed_store.close()

    events: list[object] = []
    prewarms: list[bool] = []
    synced: list[bool] = []

    host = ClipHistApp.__new__(ClipHistApp)
    host._closing = False
    host._store = None
    host._persistence_enabled = False
    host.settings = AppSettings(db_path=db_path, persist_enabled=True)
    host.history = ClipboardHistory(max_items=20)
    host._bridge = SimpleNamespace(event=SimpleNamespace(emit=events.append))
    host._sync_ui_state = lambda: None
    host._sync_panel_data = lambda: synced.append(True)
    host.panel = SimpleNamespace(isVisible=lambda: False, prewarm=lambda: prewarms.append(True))

    host._start_persistence_async()
    try:
        assert host._persistence_enabled
        assert host._store is not None

        # Simulate items captured while DB startup load is running in background.
        live_dup = ClipboardItem(ClipboardItem.now_utc(), "text", text="dup-content").prepared()
        live_new = ClipboardItem(ClipboardItem.now_utc(), "text", text="captured-during-boot").prepared()
        host.history.add(live_dup)
        host.history.add(live_new)

        deadline = time.monotonic() + 3.0
        while not events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(events) == 1

        host._handle_event(events.pop(0))
        texts = [item.text for item in host.history.items()]
        assert texts == ["captured-during-boot", "dup-content", "from-db-old"]
        assert prewarms == [True]
        assert synced == [True]
    finally:
        if host._store is not None:
            host._store.close()


def test_panel_auto_hide_guards_and_tray_debounce(monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    panel = ClipPanel(on_activate=lambda *_: None)
    try:
        panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="alpha").prepared()], [])
        panel._show_near_cursor()
        app.processEvents()

        # Stale ApplicationInactive when panel was never active must not hide it.
        panel._was_active = False
        panel._on_application_state_changed(Qt.ApplicationState.ApplicationInactive)
        app.processEvents()
        assert panel.isVisible()

        # Mid-drag, popup menu, and modal dialog must block auto-hide.
        panel._was_active = True
        monkeypatch.setattr(panel, "isActiveWindow", lambda: False)
        monkeypatch.setattr(QApplication, "activeWindow", lambda: None)

        panel._list_all._drag_starting = True
        panel._auto_hide_if_inactive()
        assert panel.isVisible()
        panel._list_all._drag_starting = False

        dummy_popup = QWidget()
        monkeypatch.setattr(QApplication, "activePopupWidget", lambda: dummy_popup)
        panel._auto_hide_if_inactive()
        assert panel.isVisible()
        monkeypatch.setattr(QApplication, "activePopupWidget", lambda: None)

        dummy_modal = QDialog()
        monkeypatch.setattr(QApplication, "activeModalWidget", lambda: dummy_modal)
        panel._auto_hide_if_inactive()
        assert panel.isVisible()
        monkeypatch.setattr(QApplication, "activeModalWidget", lambda: None)

        # Clicking outside hides panel and prevents immediate tray reopen.
        panel._on_application_state_changed(Qt.ApplicationState.ApplicationInactive)
        app.processEvents()
        assert not panel.isVisible()
        assert panel._last_auto_hide_monotonic > 0

        shown: list[bool] = []
        host = ClipHistApp.__new__(ClipHistApp)
        host.panel = SimpleNamespace(
            isVisible=lambda: False,
            _last_auto_hide_monotonic=time.monotonic(),
            _show_near_cursor=lambda: shown.append(True),
        )
        host._record_previous_foreground = lambda: None
        host._sync_panel_data = lambda: None
        host._focus_panel_window = lambda: None
        host._open_panel_from_tray()
        assert shown == []

        # Pending auto-hide timer is cancelled if panel is hidden and reopened quickly.
        panel._show_near_cursor()
        panel._was_active = True
        panel._auto_hide_timer.start()
        panel.hide()
        panel._show_near_cursor()
        assert not panel._auto_hide_timer.isActive()
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_capture_skips_password_manager_privacy_formats(monkeypatch) -> None:
    monkeypatch.setattr(capture, "open_clipboard", lambda _hwnd: nullcontext())
    monkeypatch.setattr(capture, "_cached_html_fmt", 1001)
    monkeypatch.setattr(capture, "_cached_rtf_fmt", 1002)
    monkeypatch.setattr(capture, "_cached_exclude_monitor_fmt", 2001)
    monkeypatch.setattr(capture, "_cached_viewer_ignore_fmt", 2002)
    monkeypatch.setattr(capture, "_cached_can_include_history_fmt", 2003)

    for marker in (2001, 2002):
        monkeypatch.setattr(
            capture.win32clipboard,
            "IsClipboardFormatAvailable",
            lambda fmt, m=marker: fmt in {m, win32con.CF_UNICODETEXT},
        )
        monkeypatch.setattr(capture.win32clipboard, "GetClipboardData", lambda _fmt: "secret-password")
        assert capture.capture_clipboard() is None

    # CanIncludeInClipboardHistory == 0 -> skip
    monkeypatch.setattr(
        capture.win32clipboard,
        "IsClipboardFormatAvailable",
        lambda fmt: fmt in {2003, win32con.CF_UNICODETEXT},
    )
    monkeypatch.setattr(
        capture.win32clipboard,
        "GetClipboardData",
        lambda fmt: (0).to_bytes(4, "little") if fmt == 2003 else "secret-password",
    )
    assert capture.capture_clipboard() is None

    # CanIncludeInClipboardHistory == 1 -> capture normally
    monkeypatch.setattr(
        capture.win32clipboard,
        "GetClipboardData",
        lambda fmt: (1).to_bytes(4, "little") if fmt == 2003 else "normal-text",
    )
    item = capture.capture_clipboard()
    assert isinstance(item, ClipboardItem)
    assert item.item_type == "text"
    assert item.text == "normal-text"


def test_capture_preserves_long_rich_text_for_search(monkeypatch) -> None:
    monkeypatch.setattr(capture, "open_clipboard", lambda _hwnd: nullcontext())
    monkeypatch.setattr(capture, "_cached_html_fmt", 1001)
    monkeypatch.setattr(capture, "_cached_rtf_fmt", 1002)
    monkeypatch.setattr(capture, "_cached_exclude_monitor_fmt", 2001)
    monkeypatch.setattr(capture, "_cached_viewer_ignore_fmt", 2002)
    monkeypatch.setattr(capture, "_cached_can_include_history_fmt", 2003)
    monkeypatch.setattr(capture, "_clipboard_data_size", lambda _fmt: None)

    frag = (("prefix " * 300) + "FINDME_HTML").encode("utf-8")
    header = f"Version:0.9\r\nStartFragment:00000060\r\nEndFragment:{60 + len(frag):08d}\r\n".encode("ascii")
    html_blob = header.ljust(60, b" ") + frag
    monkeypatch.setattr(capture.win32clipboard, "IsClipboardFormatAvailable", {1001}.__contains__)
    monkeypatch.setattr(capture.win32clipboard, "GetClipboardData", lambda _fmt: html_blob)

    html_item = capture.capture_clipboard()
    assert isinstance(html_item, ClipboardItem)
    assert len(html_item.text or "") > 400
    assert "findme_html" in (html_item._search_index or "")

    rtf_blob = b"{\\rtf1\\ansi " + (b"word " * 450) + b"FINDME_RTF}"
    monkeypatch.setattr(capture.win32clipboard, "IsClipboardFormatAvailable", {1002}.__contains__)
    monkeypatch.setattr(capture.win32clipboard, "GetClipboardData", lambda _fmt: rtf_blob)

    rtf_item = capture.capture_clipboard()
    assert isinstance(rtf_item, ClipboardItem)
    assert len(rtf_item.text or "") > 400
    assert "findme_rtf" in (rtf_item._search_index or "")


def test_persistence_defaults_true_and_history_caps_in_memory_blobs(tmp_path, monkeypatch) -> None:
    assert AppSettings().persist_enabled is True
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr(settings_module, "default_config_path", lambda: str(cfg))
    monkeypatch.setattr(settings_module, "is_autostart_enabled", lambda: False)
    assert load_settings().persist_enabled is True

    history = ClipboardHistory(max_items=10, max_blob_bytes=100)
    slim_db = ClipboardItem(ClipboardItem.now_utc(), "image", raw_bytes=None, raw_size=500, db_id=1).prepared()
    img1 = ClipboardItem(ClipboardItem.now_utc(), "image", raw_bytes=b"a" * 60).prepared()
    img2 = ClipboardItem(ClipboardItem.now_utc(), "image", raw_bytes=b"b" * 60).prepared()
    huge_newest = ClipboardItem(ClipboardItem.now_utc(), "image", raw_bytes=b"c" * 150).prepared()

    history.add(slim_db)
    history.add(img1)
    history.add(img2)
    # img1 should be evicted to keep total <= 100, while slim_db (0 in-memory bytes) and img2 remain.
    assert history.items() == [img2, slim_db]

    # Adding an item larger than max_blob_bytes still preserves newest (index 0) and slim rows.
    history.add(huge_newest)
    assert history.items() == [huge_newest, slim_db]


def test_chinese_ime_commit_on_list_focuses_search_and_inserts_text() -> None:
    app = QApplication.instance() or QApplication([])
    panel = ClipPanel(on_activate=lambda *_: None)
    try:
        panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="你好世界").prepared()], [])
        panel._show_near_cursor()
        app.processEvents()
        panel._list_all.setFocus()
        app.processEvents()

        assert panel._list_all.inputMethodQuery(Qt.ImEnabled) is True
        ime_event = QInputMethodEvent("", [])
        ime_event.setCommitString("你好")
        QApplication.sendEvent(panel._list_all, ime_event)

        assert panel._search.text() == "你好"
        assert panel.focusWidget() is panel._search
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_show_panel_event_dispatches_and_activates_without_hiding() -> None:
    emitted: list[object] = []
    listener = win_listener.ClipboardListener(emitted.append)
    assert listener._wnd_proc(100, WM_APP_SHOW_PANEL, 0, 0) == 0
    assert emitted == [ShowPanelEvent()]

    calls: list[str] = []
    host = ClipHistApp.__new__(ClipHistApp)
    host._settings_dialog = None
    host.panel = SimpleNamespace(
        isVisible=lambda: True,
        hide=lambda: calls.append("hide"),
        _show_near_cursor=lambda: calls.append("show"),
    )
    host._record_previous_foreground = lambda: calls.append("record")
    host._sync_panel_data = lambda: calls.append("sync")
    host._focus_panel_window = lambda: calls.append("focus")

    host._handle_event(ShowPanelEvent())
    assert calls == ["sync", "show", "focus"]


def test_settings_dialog_centers_on_screen_without_topmost_when_parent_hidden() -> None:
    app = QApplication.instance() or QApplication([])
    hidden_parent = QWidget()
    hidden_parent.move(0, 0)
    dlg = SettingsDialog(AppSettings(), lambda *_: (True, None), parent=hidden_parent)
    try:
        assert not bool(dlg.windowFlags() & Qt.WindowStaysOnTopHint)
        dlg.show()
        app.processEvents()
        area = QApplication.primaryScreen().availableGeometry()
        if area.width() > dlg.width() + 20:
            assert dlg.x() > 0
            assert dlg.y() > 0
    finally:
        dlg.close()
        dlg.deleteLater()
        hidden_parent.deleteLater()
        app.processEvents()


def test_favorites_star_confirmation_lazy_unfavorite_and_filtered_drag_guard(monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    item = ClipboardItem(ClipboardItem.now_utc(), "text", text="fav-one").prepared()
    other = ClipboardItem(ClipboardItem.now_utc(), "text", text="other-two").prepared()
    state = [("f1", item), ("f2", other)]
    removed: list[list[str]] = []
    reordered: list[list[str]] = []

    panel = ClipPanel(
        on_activate=lambda *_: None,
        get_favorites=lambda: state[:],
        toggle_favorite=lambda *_: (True, None),
        remove_favorites=lambda ids: (removed.append(ids[:]), (True, None))[1],
        reorder_favorites=lambda ids: (reordered.append(ids[:]), (True, None))[1],
    )
    try:
        panel.resize(640, 620)
        panel.set_data([], state)
        panel._tabs.setCurrentIndex(1)
        panel._apply_filter()
        panel.show()
        app.processEvents()

        # Clicking star in Favorites asks confirmation; No keeps favorite.
        monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.No)
        rect = panel._list_fav.visualItemRect(panel._list_fav.item(0))
        star_pos = QPointF(panel._list_fav.viewport().width() - 20, rect.center().y())
        QTest.mouseClick(panel._list_fav.viewport(), Qt.LeftButton, pos=star_pos.toPoint())
        assert removed == []

        # Clicking Yes removes the favorite.
        monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.Yes)
        QTest.mouseClick(panel._list_fav.viewport(), Qt.LeftButton, pos=star_pos.toPoint())
        assert removed == [["f1"]]

        # Filtering blocks drag-and-drop reorder in Favorites tab.
        panel._search.setText("other")
        panel._apply_filter()
        mime = QMimeData()
        mime.setData(MIME_FAV_REORDER, b"f2")
        drop = QDropEvent(
            QPointF(10, 10),
            Qt.MoveAction | Qt.CopyAction,
            mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        panel._list_fav.dropEvent(drop)
        assert not drop.isAccepted()
        assert reordered == []
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()

    # Unfavoriting a lazy favorite image must not load blob from DB.
    lazy_fav = ClipboardItem(ClipboardItem.now_utc(), "image", db_id=7, raw_size=4096).prepared()
    host = ClipHistApp.__new__(ClipHistApp)
    host.favorites = FavoritesStore()
    host.favorites.toggle(lazy_fav)
    blob_requests: list[tuple] = []
    host._request_blob_load = lambda *args: blob_requests.append(args)
    host._mark_data_dirty = lambda: None
    host._save_favorites_async = lambda *_: None

    ok, err = host._toggle_favorite(lazy_fav)
    assert ok and err is None
    assert blob_requests == []
    assert not host.favorites.contains(lazy_fav)


def test_poll_external_focus_hides_when_foreground_pid_leaves_even_if_qt_reports_active(monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    panel = ClipPanel(on_activate=lambda *_: None)
    try:
        panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="explorer").prepared()], [])
        monkeypatch.setattr(panel, "_foreground_pid", lambda: os.getpid())
        monkeypatch.setattr(panel, "_is_mouse_button_down", lambda: False)
        panel._show_near_cursor()
        app.processEvents()
        assert panel._focus_watch_timer.isActive()

        panel._was_active = True
        # Simulate Windows 10 Explorer taking foreground while Qt still claims panel is active.
        monkeypatch.setattr(panel, "isActiveWindow", lambda: True)
        monkeypatch.setattr(panel, "_foreground_pid", lambda: os.getpid() + 999)
        panel._poll_external_focus()
        assert not panel.isVisible()
        assert not panel._focus_watch_timer.isActive()
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_poll_external_focus_hides_on_outside_click_even_without_was_active_and_respects_guards(monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    panel = ClipPanel(on_activate=lambda *_: None)
    try:
        panel.resize(420, 460)
        panel.set_data([ClipboardItem(ClipboardItem.now_utc(), "text", text="item").prepared()], [])
        mouse_state = [False]
        monkeypatch.setattr(panel, "_foreground_pid", lambda: None)
        monkeypatch.setattr(panel, "_is_mouse_button_down", lambda: mouse_state[0])

        panel._show_near_cursor()
        app.processEvents()
        panel._was_active = False
        panel._shown_monotonic = time.monotonic() - 0.5

        inside = panel.frameGeometry().center()
        outside = QPoint(panel.frameGeometry().right() + 80, panel.frameGeometry().bottom() + 80)

        # Clicking inside panel never hides it.
        monkeypatch.setattr(QCursor, "pos", lambda: inside)
        mouse_state[0] = True
        panel._poll_external_focus()
        assert panel.isVisible()
        mouse_state[0] = False
        panel._poll_external_focus()

        # Clicking outside during drag or active modal/popup must not hide it.
        monkeypatch.setattr(QCursor, "pos", lambda: outside)
        panel._list_all._drag_starting = True
        mouse_state[0] = True
        panel._poll_external_focus()
        assert panel.isVisible()
        panel._list_all._drag_starting = False
        mouse_state[0] = False
        panel._poll_external_focus()

        dummy_modal = QDialog()
        monkeypatch.setattr(QApplication, "activeModalWidget", lambda: dummy_modal)
        mouse_state[0] = True
        panel._poll_external_focus()
        assert panel.isVisible()
        monkeypatch.setattr(QApplication, "activeModalWidget", lambda: None)
        mouse_state[0] = False
        panel._poll_external_focus()

        # Unblocked outside click edge hides panel even if _was_active was False.
        mouse_state[0] = True
        panel._poll_external_focus()
        assert not panel.isVisible()
        assert not panel._focus_watch_timer.isActive()
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()
