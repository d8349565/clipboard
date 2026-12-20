from __future__ import annotations

import sys
from datetime import datetime, timezone

import pytest

from cliphist.hotkeys import mac_keycode_from_vk, parse_hotkey_sequence
from cliphist.models import ClipboardItem
from cliphist.settings import default_app_dir

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS clipboard backend")


def test_default_app_dir_uses_application_support():
    assert default_app_dir().endswith("/Library/Application Support/ClipHist")


def test_hotkey_maps_option_c_to_macos_keycode():
    spec = parse_hotkey_sequence("Alt+C")
    assert spec is not None
    assert mac_keycode_from_vk(spec.vk) == 0x08


def test_text_roundtrip_through_nspasteboard():
    from cliphist.capture import capture_clipboard
    from cliphist.set_clipboard import set_clipboard_item

    marker = "ClipHist macOS roundtrip 42"
    item = ClipboardItem(datetime.now(timezone.utc), "text", text=marker).prepared()
    set_clipboard_item(item)

    captured = capture_clipboard()
    assert isinstance(captured, ClipboardItem)
    assert captured.item_type == "text"
    assert captured.text == marker


def test_own_clipboard_write_is_ignored_when_requested():
    from cliphist.capture import capture_clipboard
    from cliphist.set_clipboard import set_clipboard_item

    item = ClipboardItem(datetime.now(timezone.utc), "text", text="own-write").prepared()
    set_clipboard_item(item)
    assert capture_clipboard(skip_own_writes=True) is None


def test_html_and_image_roundtrip():
    from cliphist.capture import capture_clipboard
    from cliphist.set_clipboard import set_clipboard_item
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QColor, QImage

    html = b"<b>ClipHist HTML</b>"
    html_item = ClipboardItem(
        datetime.now(timezone.utc),
        "html",
        text="ClipHist HTML",
        raw_bytes=html,
    ).prepared()
    set_clipboard_item(html_item)
    captured_html = capture_clipboard()
    assert isinstance(captured_html, ClipboardItem)
    assert captured_html.item_type == "html"
    assert "ClipHist HTML" in (captured_html.text or "")

    image = QImage(8, 8, QImage.Format_RGB32)
    image.fill(QColor("red"))
    blob = QByteArray()
    buffer = QBuffer(blob)
    buffer.open(QIODevice.WriteOnly)
    assert image.save(buffer, "PNG")
    image_item = ClipboardItem(
        datetime.now(timezone.utc),
        "image",
        raw_bytes=bytes(blob),
    ).prepared()
    set_clipboard_item(image_item)
    captured_image = capture_clipboard()
    assert isinstance(captured_image, ClipboardItem)
    assert captured_image.item_type == "image"
    assert captured_image.raw_bytes
