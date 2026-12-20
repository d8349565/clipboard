from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Callable

from .hotkeys import mac_keycode_from_vk, mac_modifier_mask
from .mac_clipboard import capture_clipboard, get_clipboard_sequence_number

log = logging.getLogger(__name__)

WM_APP_SHOW_PANEL = 0x8000 + 3
_MODIFIER_BITS = (1 << 17) | (1 << 18) | (1 << 19) | (1 << 20)


@dataclass(frozen=True, slots=True)
class HotkeyEvent:
    hotkey_id: int


@dataclass(frozen=True, slots=True)
class ShowPanelEvent:
    pass


EventCallback = Callable[[object], None]


class ClipboardListener:
    def __init__(self, on_event: EventCallback) -> None:
        self._on_event = on_event
        self._thread: threading.Thread | None = None
        self._hwnd: int | None = None
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._timer_lock = threading.Lock()
        self._capture_timer: threading.Timer | None = None
        self._capture_generation = 0
        self._capture_in_progress = False
        self._capture_again = False
        self._hotkeys: dict[int, tuple[int, int]] = {}
        self._monitor = None
        self._local_monitor = None
        self._last_change_count: int | None = None
        self._pressed: set[tuple[int, int]] = set()

    @property
    def hwnd(self) -> int | None:
        return self._hwnd

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._ready_event.clear()
        with self._timer_lock:
            self._capture_generation += 1
            self._capture_again = False
        self._thread = threading.Thread(target=self._run, name="ClipboardListener", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop_event.set()
        with self._timer_lock:
            self._capture_generation += 1
            capture_timer = self._capture_timer
            self._capture_timer = None
            self._capture_again = False
        if capture_timer:
            try:
                capture_timer.cancel()
            except Exception:
                log.debug("取消剪贴板定时器异常", exc_info=True)
        self._remove_monitor()
        self._remove_local_monitor()
        if self._thread:
            self._thread.join(timeout=timeout_s)
        self._hwnd = None

    def wait_ready(self, timeout_s: float = 2.0) -> bool:
        return self._ready_event.wait(timeout=timeout_s)

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        ok, _ = self.register_hotkey_with_error(hotkey_id, modifiers, vk)
        return ok

    def register_hotkey_with_error(self, hotkey_id: int, modifiers: int, vk: int) -> tuple[bool, int]:
        keycode = mac_keycode_from_vk(vk)
        if keycode is None:
            return False, 87
        mask = mac_modifier_mask(modifiers)
        if mask == 0:
            return False, 87
        self._hotkeys[int(hotkey_id)] = (keycode, mask)
        if not self._ensure_monitor() or not self._ensure_local_monitor():
            self._hotkeys.pop(int(hotkey_id), None)
            return False, 1
        return True, 0

    def unregister_hotkey(self, hotkey_id: int) -> None:
        self._hotkeys.pop(int(hotkey_id), None)

    def request_show_panel(self) -> None:
        try:
            self._on_event(ShowPanelEvent())
        except Exception:
            log.debug("激活面板事件回调异常", exc_info=True)

    def _run(self) -> None:
        self._hwnd = 1
        self._last_change_count = get_clipboard_sequence_number()
        self._ready_event.set()
        while not self._stop_event.wait(0.25):
            current = get_clipboard_sequence_number()
            if current is None or current == self._last_change_count:
                continue
            self._last_change_count = current
            self._schedule_capture()

    def _ensure_monitor(self) -> bool:
        if self._monitor is not None:
            return True
        try:
            from AppKit import NSEvent, NSEventMaskKeyDown, NSEventMaskKeyUp

            mask = NSEventMaskKeyDown | NSEventMaskKeyUp
            self._monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(mask, self._on_ns_event)
            return self._monitor is not None
        except Exception:
            log.debug("注册全局热键监听失败", exc_info=True)
            self._monitor = None
            return False

    def _ensure_local_monitor(self) -> bool:
        if self._local_monitor is not None:
            return True
        try:
            from AppKit import NSEvent, NSEventMaskKeyDown, NSEventMaskKeyUp

            mask = NSEventMaskKeyDown | NSEventMaskKeyUp
            self._local_monitor = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                mask, self._on_local_ns_event
            )
            return self._local_monitor is not None
        except Exception:
            log.debug("注册本地热键监听失败", exc_info=True)
            self._local_monitor = None
            return False

    def _remove_monitor(self) -> None:
        monitor = self._monitor
        self._monitor = None
        self._remove_ns_monitor(monitor, "移除全局热键监听失败")

    def _remove_local_monitor(self) -> None:
        monitor = self._local_monitor
        self._local_monitor = None
        self._remove_ns_monitor(monitor, "移除本地热键监听失败")

    def _remove_ns_monitor(self, monitor, message: str) -> None:
        if monitor is None:
            return
        try:
            from AppKit import NSEvent

            NSEvent.removeMonitor_(monitor)
        except Exception:
            log.debug(message, exc_info=True)

    def _match_hotkey(self, event) -> int | None:
        from AppKit import NSEventTypeKeyDown, NSEventTypeKeyUp

        event_type = int(event.type())
        keycode = int(event.keyCode())
        flags = int(event.modifierFlags()) & _MODIFIER_BITS
        token = (keycode, flags)
        if event_type == NSEventTypeKeyUp:
            self._pressed.discard(token)
            for _hotkey_id, (wanted_key, wanted_mask) in self._hotkeys.items():
                if keycode == wanted_key and flags == wanted_mask:
                    return -1
            return None
        if event_type != NSEventTypeKeyDown:
            return None
        matched_id = None
        for hotkey_id, (wanted_key, wanted_mask) in list(self._hotkeys.items()):
            if keycode == wanted_key and flags == wanted_mask:
                matched_id = int(hotkey_id)
                break
        if matched_id is None:
            return None
        if token in self._pressed:
            return -1
        self._pressed.add(token)
        return matched_id

    def _emit_hotkey(self, hotkey_id: int) -> None:
        try:
            self._on_event(HotkeyEvent(hotkey_id=int(hotkey_id)))
        except Exception:
            log.debug("热键事件回调异常", exc_info=True)

    def _on_ns_event(self, event) -> None:
        try:
            matched_id = self._match_hotkey(event)
            if matched_id is not None and matched_id >= 0:
                self._emit_hotkey(matched_id)
        except Exception:
            log.debug("处理全局热键事件失败", exc_info=True)

    def _on_local_ns_event(self, event):
        try:
            matched_id = self._match_hotkey(event)
            if matched_id is None:
                return event
            if matched_id >= 0:
                self._emit_hotkey(matched_id)
            return None
        except Exception:
            log.debug("处理本地热键事件失败", exc_info=True)
            return event

    def _schedule_capture(self) -> None:
        timer_to_cancel: threading.Timer | None = None
        with self._timer_lock:
            if self._stop_event.is_set():
                return
            if self._capture_in_progress:
                self._capture_again = True
                return
            timer_to_cancel = self._capture_timer
            self._capture_generation += 1
            generation = self._capture_generation
            if timer_to_cancel:
                try:
                    timer_to_cancel.cancel()
                except Exception:
                    log.debug("取消剪贴板定时器异常", exc_info=True)

            timer = threading.Timer(0.12, self._do_capture, args=(generation,))
            timer.daemon = True
            self._capture_timer = timer
        timer.start()

    def _do_capture(self, generation: int | None = None) -> None:
        with self._timer_lock:
            if generation is not None and generation != self._capture_generation:
                return
            self._capture_timer = None
            if not self._hwnd or self._stop_event.is_set():
                return
            if self._capture_in_progress:
                self._capture_again = True
                return
            self._capture_in_progress = True

        hwnd = self._hwnd
        try:
            item = capture_clipboard(hwnd=hwnd, skip_own_writes=True)
            if item is not None:
                self._on_event(item)
        except Exception:
            log.debug("剪贴板捕获异常", exc_info=True)
        finally:
            with self._timer_lock:
                self._capture_in_progress = False
                capture_again = (
                    self._capture_again
                    and not self._stop_event.is_set()
                    and (generation is None or generation == self._capture_generation)
                )
                self._capture_again = False
            if capture_again:
                self._schedule_capture()
