"""Correctness tests for performance optimizations across store, favorites, SQLite, parsers, and UI."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from PySide6.QtWidgets import QApplication

from cliphist.favorites import FavoritesStore, MAX_FAVORITES
from cliphist.models import ClipboardItem
from cliphist.persistence import SQLiteHistoryStore
from cliphist.store import ClipboardHistory
from cliphist.text_util import html_to_plain_text, rtf_to_plain_text
from cliphist.ui_panel import ClipPanel, ROLE_ITEM


def test_history_incremental_blob_budget_and_record_index_stay_exact() -> None:
    now = datetime.now(timezone.utc)
    hist = ClipboardHistory(max_items=4, max_blob_bytes=100)

    a = ClipboardItem(now, "image", raw_bytes=b"a" * 40).prepared()
    b = ClipboardItem(now + timedelta(seconds=1), "image", raw_bytes=b"b" * 40).prepared()
    c = ClipboardItem(now + timedelta(seconds=2), "text", text="plain").prepared()
    d = ClipboardItem(now + timedelta(seconds=3), "image", raw_bytes=b"d" * 40).prepared()

    assert hist.add(a)
    assert hist.add(b)
    assert hist._blob_bytes_total == 80
    assert hist.contains_record(a) and hist.contains_record(b)

    assert hist.add(c)
    assert hist._blob_bytes_total == 80

    # Adding d pushes total to 120 > 100, so oldest blob item `a` is evicted.
    assert hist.add(d)
    assert hist._blob_bytes_total == 80
    assert not hist.contains_record(a)
    assert hist.contains_record(b) and hist.contains_record(c) and hist.contains_record(d)

    # mark_persisted slims `d` and reduces tracked blob bytes immediately.
    stored = hist.mark_persisted(d, 10)
    assert stored is not None and stored.raw_bytes is None
    assert hist._blob_bytes_total == 40
    assert hist.contains_record(stored)

    # Deleting `b` brings total blob bytes back to 0.
    removed = hist.remove_many_items([b])
    assert len(removed) == 1
    assert hist._blob_bytes_total == 0
    assert not hist.contains_record(b)


def test_favorites_index_stays_consistent_across_all_mutations() -> None:
    now = datetime.now(timezone.utc)
    store = FavoritesStore()
    items = [ClipboardItem(now + timedelta(seconds=i), "text", text=f"fav-{i}").prepared() for i in range(10)]

    for it in items:
        store.add_or_promote(it)
    assert all(store.contains(it) for it in items)

    # Toggle removes existing item
    added, fid = store.toggle(items[3])
    assert not added
    assert not store.contains(items[3])

    # Replace item updates id index
    updated = ClipboardItem(now, "text", text="fav-5-edited").prepared()
    assert store.replace_item(items[5], updated)
    assert not store.contains(items[5])
    assert store.contains(updated)

    # Batch remove updates id index
    ids_to_drop = [items[0]._fingerprint, items[1]._fingerprint]
    assert store.remove_many_by_id(ids_to_drop) == 2
    assert not store.contains(items[0])
    assert not store.contains(items[1])


def test_sqlite_cutoff_trim_keeps_exact_newest_rows_with_tied_timestamps(tmp_path) -> None:
    db = SQLiteHistoryStore(str(tmp_path / "trim.sqlite3"))
    try:
        same_ts = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        ids = []
        for i in range(10):
            row_id = db.insert(ClipboardItem(same_ts, "text", text=f"tied-{i}").prepared())
            ids.append(row_id)
        db.trim_to_limit(4)
        remaining = db.load_recent_slim(20)
        assert [it.db_id for it in remaining] == list(reversed(ids[-4:]))
    finally:
        db.close()


def test_optimized_html_and_rtf_parsers_preserve_semantics() -> None:
    # Large HTML with leading <script> block followed by real text
    big_script = "<script>" + ("var x = 1; " * 2500) + "</script>"
    big_body = "<p>Hello &amp; <b>World</b></p>" + ("<p>trailing text</p>" * 2000)
    out = html_to_plain_text(big_script + big_body, max_len=20)
    assert out.startswith("Hello & World")
    assert len(out) == 20

    # RTF with unicode, hex escapes, escaped braces, soft newline (\\\r\n), +param, and ignorable destination
    rtf = rb"{\rtf1\ansi {\*\generator Test}{\fonttbl{\f0 Arial;}}Hello \u+20013?\'21 \{ok\}" + b"\\\r\nSecond}"
    assert rtf_to_plain_text(rtf) == "Hello 中! {ok}\nSecond"


def test_panel_single_prepend_and_prefix_search_narrowing() -> None:
    app = QApplication.instance() or QApplication([])
    now = datetime.now(timezone.utc)
    items = [
        ClipboardItem(now - timedelta(seconds=i), "text", text=f"alpha-{i}" if i % 2 == 0 else f"beta-{i}").prepared()
        for i in range(120)
    ]
    panel = ClipPanel(on_activate=lambda *_: None)
    try:
        panel.resize(640, 620)
        panel.show()
        panel.set_data(items, [])
        app.processEvents()
        assert panel._list_all.count() == panel._PAGE_SIZE
        assert panel._list_all.item(0).data(ROLE_ITEM) is items[0]

        # Prepend one brand-new item -> fast prepend path shifts cleanly without losing count
        fresh = ClipboardItem(now + timedelta(seconds=1), "text", text="brand-new-top").prepared()
        panel.set_data([fresh, *items], [])
        assert panel._list_all.count() == panel._PAGE_SIZE
        assert panel._list_all.item(0).data(ROLE_ITEM) is fresh
        assert panel._list_all.item(1).data(ROLE_ITEM) is items[0]

        # Prefix-incremental search matches exact subset and resets cleanly on backspace
        panel._search.setText("alpha")
        panel._filter_timer.stop()
        panel._apply_filter()
        assert len(panel._filtered_items) == 60

        panel._search.setText("alpha-10")
        panel._filter_timer.stop()
        panel._apply_filter()
        assert [it.text for it in panel._filtered_items] == ["alpha-10", "alpha-100", "alpha-102", "alpha-104", "alpha-106", "alpha-108"]

        panel._search.setText("alpha")
        panel._filter_timer.stop()
        panel._apply_filter()
        assert len(panel._filtered_items) == 60
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()
