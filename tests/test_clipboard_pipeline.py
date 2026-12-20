from __future__ import annotations

import sys

from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from cliphist.models import ClipboardItem
from cliphist.text_util import SHORT_TEXT_LIMIT, trim_plain_text

if sys.platform == "win32":
    import win32con
    import win32clipboard

    import cliphist.capture as capture
    import cliphist.set_clipboard as set_clipboard
    import cliphist.win_listener as win_listener
    from cliphist.clipboard_util import open_clipboard
else:
    win32con = None
    win32clipboard = None
    capture = None
    set_clipboard = None
    win_listener = None
    open_clipboard = None

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows clipboard APIs")


def _image(payload: bytes) -> ClipboardItem:
    return ClipboardItem(datetime.now(timezone.utc), "image", raw_bytes=payload)


@windows_only
def test_image_capture_checks_hglobal_size_before_copying(monkeypatch) -> None:
    dibv5_fmt = getattr(win32con, "CF_DIBV5", 17)
    available = {dibv5_fmt, win32con.CF_DIB}
    copied_formats: list[int] = []

    monkeypatch.setattr(
        capture.win32clipboard,
        "IsClipboardFormatAvailable",
        lambda fmt: fmt in available,
    )
    monkeypatch.setattr(
        capture,
        "_clipboard_data_size",
        lambda fmt: 10 if fmt == dibv5_fmt else None,
    )

    def get_data(fmt: int) -> bytes:
        copied_formats.append(fmt)
        return b"dib"

    monkeypatch.setattr(capture.win32clipboard, "GetClipboardData", get_data)

    payload, oversized = capture._capture_image_bytes(max_bytes=4)

    assert payload == b"dib"
    assert oversized == 0
    assert copied_formats == [win32con.CF_DIB]


@windows_only
def test_image_capture_reports_largest_oversized_format_without_copy(monkeypatch) -> None:
    dibv5_fmt = getattr(win32con, "CF_DIBV5", 17)
    available = {dibv5_fmt, win32con.CF_DIB}
    get_data = Mock(side_effect=AssertionError("oversized HGLOBAL must not be copied"))

    monkeypatch.setattr(
        capture.win32clipboard,
        "IsClipboardFormatAvailable",
        lambda fmt: fmt in available,
    )
    monkeypatch.setattr(
        capture,
        "_clipboard_data_size",
        lambda fmt: 10 if fmt == dibv5_fmt else 7,
    )
    monkeypatch.setattr(capture.win32clipboard, "GetClipboardData", get_data)

    payload, oversized = capture._capture_image_bytes(max_bytes=4)

    assert payload is None
    assert oversized == 10
    get_data.assert_not_called()


@windows_only
def test_image_capture_falls_back_when_one_format_cannot_be_read(monkeypatch) -> None:
    dibv5_fmt = getattr(win32con, "CF_DIBV5", 17)
    monkeypatch.setattr(capture.win32clipboard, "IsClipboardFormatAvailable", lambda fmt: True)
    monkeypatch.setattr(capture, "_clipboard_data_size", lambda fmt: None)
    monkeypatch.setattr(
        capture.win32clipboard,
        "GetClipboardData",
        Mock(side_effect=[RuntimeError("provider busy"), b"dib"]),
    )

    payload, oversized = capture._capture_image_bytes(max_bytes=64)

    assert payload == b"dib"
    assert oversized == 0


@windows_only
def test_capture_returns_oversized_notice_without_history_item(monkeypatch) -> None:
    dibv5_fmt = getattr(win32con, "CF_DIBV5", 17)
    image_formats = {dibv5_fmt, win32con.CF_DIB}
    monkeypatch.setattr(capture, "open_clipboard", lambda hwnd: nullcontext())
    monkeypatch.setattr(capture, "_cached_html_fmt", 1001)
    monkeypatch.setattr(capture, "_cached_rtf_fmt", 1002)
    monkeypatch.setattr(
        capture.win32clipboard,
        "IsClipboardFormatAvailable",
        lambda fmt: fmt in image_formats,
    )
    monkeypatch.setattr(
        capture,
        "_clipboard_data_size",
        lambda fmt: capture.MAX_IMAGE_BYTES + (100 if fmt == dibv5_fmt else 90),
    )
    monkeypatch.setattr(capture.win32clipboard, "GetClipboardData", Mock())

    result = capture.capture_clipboard()

    assert isinstance(result, capture.OversizedClipboardNotice)
    assert result.item_type == "image"
    assert result.size == capture.MAX_IMAGE_BYTES + 100
    assert result.limit == capture.MAX_IMAGE_BYTES


@windows_only
def test_capture_continues_to_image_when_rich_format_read_fails(monkeypatch) -> None:
    dibv5_fmt = getattr(win32con, "CF_DIBV5", 17)
    monkeypatch.setattr(capture, "open_clipboard", lambda hwnd: nullcontext())
    monkeypatch.setattr(capture, "_cached_html_fmt", 1001)
    monkeypatch.setattr(capture, "_cached_rtf_fmt", 1002)
    monkeypatch.setattr(
        capture.win32clipboard,
        "IsClipboardFormatAvailable",
        lambda fmt: fmt in {1001, dibv5_fmt},
    )
    monkeypatch.setattr(capture, "_clipboard_data_size", lambda fmt: None)
    monkeypatch.setattr(
        capture.win32clipboard,
        "GetClipboardData",
        Mock(side_effect=[RuntimeError("HTML provider busy"), b"dib"]),
    )

    result = capture.capture_clipboard()

    assert isinstance(result, ClipboardItem)
    assert result.item_type == "image"
    assert result.raw_bytes == b"dib"


@windows_only
def test_open_clipboard_does_not_sleep_after_final_failed_attempt(monkeypatch) -> None:
    open_clipboard_mock = Mock(side_effect=[RuntimeError("busy")] * 3)
    close_clipboard_mock = Mock()
    sleeps: list[float] = []
    monkeypatch.setattr(win32clipboard, "OpenClipboard", open_clipboard_mock)
    monkeypatch.setattr(win32clipboard, "CloseClipboard", close_clipboard_mock)
    monkeypatch.setattr("cliphist.clipboard_util.time.sleep", sleeps.append)

    with pytest.raises(RuntimeError, match="busy"):
        with open_clipboard(hwnd=1, retries=3, delay_s=0.01):
            pass

    assert open_clipboard_mock.call_count == 3
    assert sleeps == [0.01, 0.01]
    close_clipboard_mock.assert_not_called()


@pytest.mark.parametrize("source, expected", [
    (" \r\n  编号  123 \n", "编号  123"),
    ("  Hello, world! \r\n", "Hello, world!"),
    ("\u3000第一行\r\n  第二行\u2029", "第一行\r\n  第二行"),
    ("  " + "a" * 1000 + "\n", "a" * 1000),
    ("\n " + "a" * (SHORT_TEXT_LIMIT - 2) + "\nb ", "a" * (SHORT_TEXT_LIMIT - 2) + "\nb"),
])
def test_trim_only_outer_whitespace(source, expected):
    assert trim_plain_text(source) == expected


@pytest.mark.parametrize("source", [
    "", " \r\n ", "\t库存\r\n", "名称\t数量\r\n", "名称\t\r\n",
    " 商品,数量\r\n苹果,3\r\n", " 1,2,3\n", " 苹果,3\r\n", " 名称;数量\n", " | 名称 | 数量 |\n",
    " " + "a" * (SHORT_TEXT_LIMIT - 1) + "\nb ",
])
def test_trim_preserves_whitespace_tables_and_long_multiline_text(source):
    assert trim_plain_text(source) == source


@pytest.mark.parametrize("kind, raw", [
    ("text", None),
    ("html", b"<p>001234567890123456</p>"),
    ("rtf", br"{\rtf1\ansi 001234567890123456}"),
])
@windows_only
def test_numeric_text_never_goes_through_the_clipboard_handle_api(monkeypatch, kind, raw):
    writes = []
    monkeypatch.setattr(set_clipboard, "open_clipboard", lambda hwnd: nullcontext())
    monkeypatch.setattr(win32clipboard, "EmptyClipboard", Mock())
    monkeypatch.setattr(win32clipboard, "RegisterClipboardFormat", lambda _: 1234)
    monkeypatch.setattr(win32clipboard, "SetClipboardText", lambda text, fmt: writes.append(("text", fmt, text)))
    monkeypatch.setattr(win32clipboard, "SetClipboardData", lambda fmt, data: writes.append(("data", fmt, data)))
    digits = "001234567890123456"
    item = ClipboardItem(ClipboardItem.now_utc(), kind, text=digits, raw_bytes=raw).prepared()

    set_clipboard.set_clipboard_item(item)

    expected = [("text", win32con.CF_UNICODETEXT, digits)]
    if raw:
        expected.append(("data", 1234, raw))
    assert writes == expected


@windows_only
def test_trim_is_opt_in_and_does_not_modify_original_or_rich_text(monkeypatch):
    write = Mock()
    monkeypatch.setattr(set_clipboard, "open_clipboard", lambda hwnd: nullcontext())
    monkeypatch.setattr(win32clipboard, "EmptyClipboard", Mock())
    monkeypatch.setattr(win32clipboard, "SetClipboardText", write)
    monkeypatch.setattr(win32clipboard, "SetClipboardData", Mock())
    monkeypatch.setattr(win32clipboard, "RegisterClipboardFormat", lambda _: 1234)
    source = "  value \r\n"
    item = ClipboardItem(ClipboardItem.now_utc(), "text", text=source).prepared()
    set_clipboard.set_clipboard_item(item)
    write.assert_called_with(source, win32con.CF_UNICODETEXT)
    set_clipboard.set_clipboard_item(item, trim_text_edges=True)
    write.assert_called_with("value", win32con.CF_UNICODETEXT)
    assert item.text == source
    for kind in ("html", "rtf"):
        rich = ClipboardItem(item.created_at, kind, text=source)
        set_clipboard.set_clipboard_item(rich, trim_text_edges=True)
        write.assert_called_with(source, win32con.CF_UNICODETEXT)


@windows_only
def test_set_image_rejects_missing_blob_before_emptying_clipboard(monkeypatch) -> None:
    empty = Mock()
    monkeypatch.setattr(set_clipboard, "open_clipboard", Mock(side_effect=AssertionError("must not open")))
    monkeypatch.setattr(set_clipboard.win32clipboard, "EmptyClipboard", empty)

    with pytest.raises(set_clipboard.ClipboardPayloadError, match="不可用"):
        set_clipboard.set_clipboard_item(_image(b""))

    empty.assert_not_called()


@windows_only
def test_set_image_rejects_oversized_blob_before_emptying_clipboard(monkeypatch) -> None:
    empty = Mock()
    monkeypatch.setattr(set_clipboard, "MAX_IMAGE_BYTES", 4)
    monkeypatch.setattr(set_clipboard, "open_clipboard", Mock(side_effect=AssertionError("must not open")))
    monkeypatch.setattr(set_clipboard.win32clipboard, "EmptyClipboard", empty)

    with pytest.raises(set_clipboard.ClipboardPayloadError, match="超过上限"):
        set_clipboard.set_clipboard_item(_image(b"12345"))

    empty.assert_not_called()


@windows_only
def test_set_image_preserves_original_dib_bytes(monkeypatch) -> None:
    calls: list[tuple[int, object]] = []
    monkeypatch.setattr(set_clipboard, "open_clipboard", lambda hwnd: nullcontext())
    monkeypatch.setattr(set_clipboard.win32clipboard, "EmptyClipboard", lambda: calls.append((-1, None)))
    monkeypatch.setattr(
        set_clipboard.win32clipboard,
        "SetClipboardData",
        lambda fmt, value: calls.append((fmt, value)),
    )

    payload = b"DIBV5-payload-without-reencoding"
    set_clipboard.set_clipboard_item(_image(payload))

    assert calls == [(-1, None), (win32con.CF_DIB, payload)]


@windows_only
def test_listener_ignores_cancelled_timer_generation(monkeypatch) -> None:
    timers = []

    class FakeTimer:
        def __init__(self, interval, callback, args=()):
            self.interval = interval
            self.callback = callback
            self.args = args
            self.cancelled = False
            timers.append(self)

        def cancel(self):
            self.cancelled = True

        def start(self):
            pass

    monkeypatch.setattr(win_listener.threading, "Timer", FakeTimer)
    capture_mock = Mock(return_value=None)
    monkeypatch.setattr(win_listener, "capture_clipboard", capture_mock)

    listener = win_listener.ClipboardListener(Mock())
    listener._hwnd = 123
    listener._stop_event.clear()
    listener._schedule_capture()
    listener._schedule_capture()

    assert timers[0].cancelled
    timers[0].callback(*timers[0].args)
    capture_mock.assert_not_called()
    timers[1].callback(*timers[1].args)
    capture_mock.assert_called_once()
    assert capture_mock.call_args.kwargs["hwnd"] == 123
