from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

from .clipboard_util import clipboard_is_owned_by, get_clipboard_sequence_number, open_clipboard
from .models import ClipboardItem, MAX_IMAGE_BYTES, MAX_RICH_RAW_BYTES
from .text_util import html_fragment_preview as _extract_html_fragment_preview
from .text_util import rtf_to_plain_text as _rtf_preview
from .text_util import trim_plain_text


HTML_FORMAT_NAME = "HTML Format"
RTF_FORMAT_NAME = "Rich Text Format"


class ClipboardPayloadError(ValueError):
    """Raised before changing the clipboard when an item cannot be written."""


def _validate_item(item: ClipboardItem) -> None:
    """Validate payload sizes and required blobs before EmptyClipboard()."""
    if item.item_type not in {"text", "files", "image", "html", "rtf"}:
        raise ClipboardPayloadError(f"unsupported item_type: {item.item_type}")

    if item.image_bytes is not None and len(item.image_bytes) > MAX_IMAGE_BYTES:
        raise ClipboardPayloadError(
            f"辅助图片负载超过上限（{len(item.image_bytes)} bytes，限制 {MAX_IMAGE_BYTES} bytes）"
        )

    if item.item_type == "image":
        if not item.raw_bytes:
            raise ClipboardPayloadError("图片内容不可用，无法写入剪贴板")
        if len(item.raw_bytes) > MAX_IMAGE_BYTES:
            raise ClipboardPayloadError(
                f"图片负载超过上限（{len(item.raw_bytes)} bytes，限制 {MAX_IMAGE_BYTES} bytes）"
            )
    elif item.item_type in {"html", "rtf"} and item.raw_bytes is not None:
        if len(item.raw_bytes) > MAX_RICH_RAW_BYTES:
            raise ClipboardPayloadError(
                f"富文本负载超过上限（{len(item.raw_bytes)} bytes，限制 {MAX_RICH_RAW_BYTES} bytes）"
            )


def _plain_text_for_item(item: ClipboardItem, trim_text_edges: bool) -> str:
    plain_text = item.text or ""
    if item.item_type == "text" and trim_text_edges:
        return trim_plain_text(plain_text)
    if item.item_type == "html" and item.raw_bytes:
        return _extract_html_fragment_preview(item.raw_bytes, max_len=65536) or plain_text
    if item.item_type == "rtf" and item.raw_bytes:
        return _rtf_preview(item.raw_bytes, max_len=65536) or plain_text
    return plain_text


if sys.platform != "darwin":
    import win32clipboard
    import win32con

    def _set_image_if_any(item: ClipboardItem) -> None:
        if not item.image_bytes:
            return
        win32clipboard.SetClipboardData(win32con.CF_DIB, item.image_bytes)


def set_clipboard_item(
    item: ClipboardItem,
    hwnd: int | None = None,
    *,
    track_sequence: bool = False,
    trim_text_edges: bool = False,
) -> int | None:
    """Write an item and optionally return its final clipboard sequence."""
    # Validate before opening and, especially, before EmptyClipboard(). A
    # failed lazy blob load must not erase the user's current clipboard.
    _validate_item(item)
    plain_text = _plain_text_for_item(item, trim_text_edges)

    if sys.platform == "darwin":
        from .mac_clipboard import write_clipboard_item

        try:
            sequence = write_clipboard_item(item, plain_text)
        except ClipboardPayloadError:
            raise
        except Exception as exc:
            raise ClipboardPayloadError(str(exc)) from exc
        if track_sequence:
            return sequence
        return None

    rich_format: int | None = None
    if item.item_type == "html":
        rich_format = win32clipboard.RegisterClipboardFormat(HTML_FORMAT_NAME)
    elif item.item_type == "rtf":
        rich_format = win32clipboard.RegisterClipboardFormat(RTF_FORMAT_NAME)
    if item.item_type in {"html", "rtf"} and not rich_format:
        raise ClipboardPayloadError("无法注册剪贴板富文本格式")

    with open_clipboard(hwnd):
        win32clipboard.EmptyClipboard()

        if item.item_type in ("text", "html", "rtf"):
            # SetClipboardData can interpret a numeric string as a native handle.
            # Write Unicode text first so it also survives a failed rich-format write.
            win32clipboard.SetClipboardText(plain_text, win32con.CF_UNICODETEXT)
            if rich_format and item.raw_bytes:
                win32clipboard.SetClipboardData(rich_format, item.raw_bytes)
            _set_image_if_any(item)
        elif item.item_type == "files":
            win32clipboard.SetClipboardData(win32con.CF_HDROP, list(item.file_paths or ()))
        elif item.item_type == "image":
            raw_bytes = item.raw_bytes
            if raw_bytes is None:  # guarded by _validate_item; keep API defensive
                raise ClipboardPayloadError("图片内容不可用，无法写入剪贴板")
            win32clipboard.SetClipboardData(win32con.CF_DIB, raw_bytes)

    if track_sequence and hwnd:
        # Windows can add synthesized formats when the write closes. Reopen to
        # check ownership and read the final sequence without a concurrent writer.
        try:
            with open_clipboard(hwnd):
                if clipboard_is_owned_by(hwnd):
                    return get_clipboard_sequence_number()
        except Exception:
            log.debug("确认剪贴板写入序列失败", exc_info=True)
    return None
