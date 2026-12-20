"""Platform facade for foreground windows, paste, and opening folders."""
from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger(__name__)


def foreground_token() -> int | None:
    if sys.platform == "darwin":
        from .mac_desktop import foreground_token as _impl

        return _impl()
    if os.name != "nt":
        return None
    try:
        import win32gui

        hwnd = int(win32gui.GetForegroundWindow() or 0)
        if not hwnd:
            return None
        window_class = win32gui.GetClassName(hwnd)
        if window_class in {"Shell_TrayWnd", "NotifyIconOverflowWindow"}:
            return None
        return hwnd
    except Exception:
        log.debug("读取前台窗口失败", exc_info=True)
        return None


def window_is_valid(token: int | None) -> bool:
    if not token:
        return False
    if sys.platform == "darwin":
        from .mac_desktop import window_is_valid as _impl

        return _impl(token)
    if os.name != "nt":
        return False
    try:
        import win32gui

        return bool(win32gui.IsWindow(int(token)))
    except Exception:
        return False


def activate_token(token: int | None) -> bool:
    if not token:
        return False
    if sys.platform == "darwin":
        from .mac_desktop import activate_token as _impl

        return _impl(token)
    if os.name != "nt":
        return False
    try:
        import win32gui

        win32gui.SetForegroundWindow(int(token))
        return True
    except Exception:
        log.debug("激活原窗口失败", exc_info=True)
        return False


def token_is_foreground(token: int | None) -> bool:
    if not token:
        return False
    if sys.platform == "darwin":
        from .mac_desktop import token_is_foreground as _impl

        return _impl(token)
    if os.name != "nt":
        return False
    try:
        import win32gui

        return int(win32gui.GetForegroundWindow() or 0) == int(token)
    except Exception:
        return False


def modifiers_are_down() -> bool:
    if sys.platform == "darwin":
        from .mac_desktop import modifiers_are_down as _impl

        return _impl()
    if os.name != "nt":
        return False
    try:
        import win32api
        import win32con

        modifiers = (
            win32con.VK_CONTROL,
            win32con.VK_MENU,
            win32con.VK_SHIFT,
            win32con.VK_LWIN,
            win32con.VK_RWIN,
        )
        return any(win32api.GetAsyncKeyState(key) & 0x8000 for key in modifiers)
    except Exception:
        return False


def send_paste_shortcut() -> None:
    if sys.platform == "darwin":
        from .mac_desktop import send_paste_shortcut as _impl

        _impl()
        return
    import win32api
    import win32con

    win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
    win32api.keybd_event(ord("V"), 0, 0, 0)
    win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
    win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)


def release_paste_shortcut() -> None:
    if sys.platform == "darwin" or os.name != "nt":
        return
    try:
        import win32api
        import win32con

        win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
    except Exception:
        log.debug("释放粘贴按键失败", exc_info=True)


def focus_panel_window(widget) -> None:
    if sys.platform == "darwin":
        from .mac_desktop import focus_panel_window as _impl

        _impl(widget)
        return
    try:
        widget.raise_()
        widget.activateWindow()
    except Exception:
        pass
    if os.name != "nt":
        return
    try:
        import ctypes

        hwnd = int(widget.winId())
        if not hwnd:
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fg = user32.GetForegroundWindow()
        if fg and int(fg) != hwnd:
            fg_tid = int(user32.GetWindowThreadProcessId(ctypes.c_void_p(int(fg)), None) or 0)
            cur_tid = int(kernel32.GetCurrentThreadId() or 0)
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                try:
                    user32.BringWindowToTop(ctypes.c_void_p(hwnd))
                    user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
                    user32.SetActiveWindow(ctypes.c_void_p(hwnd))
                finally:
                    if attached:
                        user32.AttachThreadInput(fg_tid, cur_tid, False)
                return
        user32.BringWindowToTop(ctypes.c_void_p(hwnd))
        user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
    except Exception:
        log.debug("聚焦面板失败", exc_info=True)


def open_path(path: str) -> None:
    if sys.platform == "darwin":
        from .mac_desktop import open_path as _impl

        _impl(path)
        return
    os.startfile(path)  # type: ignore[attr-defined]


def paste_shortcut_label() -> str:
    from .hotkeys import paste_shortcut_label as _impl

    return _impl()
