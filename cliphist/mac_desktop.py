"""macOS desktop helpers: foreground app, paste, folders, and mouse state."""
from __future__ import annotations

import logging
import os
import subprocess

log = logging.getLogger(__name__)

# NSEventModifierFlag bits used when checking held modifiers before paste.
_MOD_MASK = (1 << 17) | (1 << 18) | (1 << 19) | (1 << 20)
_KVK_ANSI_V = 0x09
_KVK_COMMAND = 0x37


def _workspace():
    from AppKit import NSWorkspace

    return NSWorkspace.sharedWorkspace()


def foreground_token() -> int | None:
    try:
        app = _workspace().frontmostApplication()
        if app is None:
            return None
        pid = int(app.processIdentifier())
        if pid <= 0 or pid == os.getpid():
            return None
        return pid
    except Exception:
        log.debug("读取前台应用失败", exc_info=True)
        return None


def window_is_valid(token: int | None) -> bool:
    if not token:
        return False
    try:
        from AppKit import NSRunningApplication

        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(token))
        return app is not None and not bool(app.isTerminated())
    except Exception:
        log.debug("检查前台应用是否仍在运行失败", exc_info=True)
        return False


def activate_token(token: int | None) -> bool:
    if not window_is_valid(token):
        return False
    try:
        from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication

        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(token))
        return bool(app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
    except Exception:
        log.debug("激活原应用失败", exc_info=True)
        return False


def token_is_foreground(token: int | None) -> bool:
    if not token:
        return False
    current = foreground_token()
    return current == int(token)


def modifiers_are_down() -> bool:
    try:
        from AppKit import NSEvent

        return bool(int(NSEvent.modifierFlags()) & _MOD_MASK)
    except Exception:
        log.debug("读取修饰键状态失败", exc_info=True)
        return False


def send_paste_shortcut() -> None:
    from Quartz import (
        CGEventCreateKeyboardEvent,
        CGEventPost,
        CGEventSetFlags,
        kCGEventFlagMaskCommand,
        kCGHIDEventTap,
    )

    command_down = CGEventCreateKeyboardEvent(None, _KVK_COMMAND, True)
    v_down = CGEventCreateKeyboardEvent(None, _KVK_ANSI_V, True)
    v_up = CGEventCreateKeyboardEvent(None, _KVK_ANSI_V, False)
    command_up = CGEventCreateKeyboardEvent(None, _KVK_COMMAND, False)
    for event in (command_down, v_down, v_up, command_up):
        CGEventSetFlags(event, kCGEventFlagMaskCommand)
    CGEventPost(kCGHIDEventTap, command_down)
    CGEventPost(kCGHIDEventTap, v_down)
    CGEventPost(kCGHIDEventTap, v_up)
    CGEventPost(kCGHIDEventTap, command_up)


def focus_panel_window(widget) -> None:
    try:
        widget.raise_()
        widget.activateWindow()
        from AppKit import NSApplication, NSApplicationActivateIgnoringOtherApps

        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        NSApplication.sharedApplication().activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    except Exception:
        try:
            widget.raise_()
            widget.activateWindow()
        except Exception:
            log.debug("聚焦面板失败", exc_info=True)


def open_path(path: str) -> None:
    subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def foreground_pid() -> int | None:
    try:
        app = _workspace().frontmostApplication()
        if app is None:
            return None
        pid = int(app.processIdentifier())
        return pid if pid > 0 else None
    except Exception:
        return None


def mouse_buttons_down() -> bool:
    try:
        from AppKit import NSEvent

        return int(NSEvent.pressedMouseButtons()) != 0
    except Exception:
        return False
