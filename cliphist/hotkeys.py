from __future__ import annotations

import sys
from dataclasses import dataclass


# Keep the historic Win32 bit values so saved settings and Windows registration
# stay compatible. macOS maps these bits onto Cocoa/Carbon modifiers.
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21
VK_NEXT = 0x22
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_INSERT = 0x2D
VK_DELETE = 0x2E


@dataclass(frozen=True, slots=True)
class HotkeySpec:
    display: str
    modifiers: int
    vk: int


_KEY_ALIASES: dict[str, str] = {
    "CONTROL": "CTRL",
    "LCTRL": "CTRL",
    "RCTRL": "CTRL",
    "L_CONTROL": "CTRL",
    "R_CONTROL": "CTRL",
    "ALTGR": "ALT",
    "OPTION": "ALT",
    "RETURN": "ENTER",
    "ESCAPE": "ESC",
    "PGUP": "PAGEUP",
    "PGDN": "PAGEDOWN",
    "PGDOWN": "PAGEDOWN",
    "DEL": "DELETE",
    "INS": "INSERT",
    "PRIOR": "PAGEUP",
    "NEXT": "PAGEDOWN",
}


_VK_MAP: dict[str, int] = {
    "BACKSPACE": VK_BACK,
    "TAB": VK_TAB,
    "ENTER": VK_RETURN,
    "ESC": VK_ESCAPE,
    "SPACE": VK_SPACE,
    "LEFT": VK_LEFT,
    "RIGHT": VK_RIGHT,
    "UP": VK_UP,
    "DOWN": VK_DOWN,
    "HOME": VK_HOME,
    "END": VK_END,
    "PAGEUP": VK_PRIOR,
    "PAGEDOWN": VK_NEXT,
    "INSERT": VK_INSERT,
    "DELETE": VK_DELETE,
}

for i in range(1, 25):
    _VK_MAP[f"F{i}"] = 0x6F + i


# Carbon/NSEvent virtual key codes, keyed by the Win32-style vk stored in HotkeySpec.
_MAC_KEYCODE_FROM_VK: dict[int, int] = {
    VK_RETURN: 0x24,
    VK_TAB: 0x30,
    VK_SPACE: 0x31,
    VK_BACK: 0x33,
    VK_ESCAPE: 0x35,
    VK_DELETE: 0x75,
    VK_INSERT: 0x72,
    VK_HOME: 0x73,
    VK_END: 0x77,
    VK_PRIOR: 0x74,
    VK_NEXT: 0x79,
    VK_LEFT: 0x7B,
    VK_RIGHT: 0x7C,
    VK_DOWN: 0x7D,
    VK_UP: 0x7E,
    0x70: 0x7A,  # F1
    0x71: 0x78,
    0x72: 0x63,
    0x73: 0x76,
    0x74: 0x60,
    0x75: 0x61,
    0x76: 0x62,
    0x77: 0x64,
    0x78: 0x65,
    0x79: 0x6D,
    0x7A: 0x67,
    0x7B: 0x6F,
    0x7C: 0x69,
    0x7D: 0x6B,
    0x7E: 0x71,
    0x7F: 0x6A,
    0x80: 0x40,
    0x81: 0x4F,
    0x82: 0x50,
    0x83: 0x5A,  # F20
}

_MAC_ANSI_LETTERS = {
    "A": 0x00, "S": 0x01, "D": 0x02, "F": 0x03, "H": 0x04, "G": 0x05, "Z": 0x06,
    "X": 0x07, "C": 0x08, "V": 0x09, "B": 0x0B, "Q": 0x0C, "W": 0x0D, "E": 0x0E,
    "R": 0x0F, "Y": 0x10, "T": 0x11, "O": 0x1F, "U": 0x20, "I": 0x22, "P": 0x23,
    "L": 0x25, "J": 0x26, "K": 0x28, "N": 0x2D, "M": 0x2E,
}
_MAC_ANSI_DIGITS = {
    "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "5": 0x17,
    "6": 0x16, "7": 0x1A, "8": 0x1C, "9": 0x19, "0": 0x1D,
}
for _ch, _code in {**_MAC_ANSI_LETTERS, **_MAC_ANSI_DIGITS}.items():
    _MAC_KEYCODE_FROM_VK[ord(_ch)] = _code


def parse_hotkey_sequence(seq: str) -> HotkeySpec | None:
    if not seq:
        return None

    seq = seq.strip()
    for sep in (",", "，", "、"):
        if sep in seq:
            seq = seq.split(sep, 1)[0].strip()
            break
    seq = seq.replace("＋", "+").replace("﹢", "+")
    parts = [p.strip() for p in seq.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return None

    modifiers = 0
    key_part: str | None = None

    for raw in parts:
        token = raw.upper()
        token = _KEY_ALIASES.get(token, token)

        if token in ("CTRL",):
            modifiers |= MOD_CONTROL
            continue
        if token in ("SHIFT",):
            modifiers |= MOD_SHIFT
            continue
        if token in ("ALT",):
            modifiers |= MOD_ALT
            continue
        if token in ("WIN", "META", "CMD", "COMMAND"):
            modifiers |= MOD_WIN
            continue

        if key_part is None:
            key_part = token
        else:
            return None

    if key_part is None:
        return None

    vk = _vk_from_key(key_part)
    if vk is None:
        return None

    display = format_hotkey_display(modifiers, vk)
    return HotkeySpec(display=display, modifiers=modifiers, vk=vk)


def _vk_from_key(key: str) -> int | None:
    if key in _VK_MAP:
        return _VK_MAP[key]

    if len(key) == 1:
        ch = key.upper()
        if "A" <= ch <= "Z":
            return ord(ch)
        if "0" <= ch <= "9":
            return ord(ch)
    return None


def format_hotkey_display(modifiers: int, vk: int) -> str:
    parts: list[str] = []
    if modifiers & MOD_CONTROL:
        parts.append("Ctrl")
    if modifiers & MOD_SHIFT:
        parts.append("Shift")
    if modifiers & MOD_ALT:
        parts.append("Alt")
    if modifiers & MOD_WIN:
        parts.append("Win")

    key = _key_name_from_vk(vk)
    parts.append(key)
    return "+".join(parts)


def _key_name_from_vk(vk: int) -> str:
    if ord("A") <= vk <= ord("Z"):
        return chr(vk)
    if ord("0") <= vk <= ord("9"):
        return chr(vk)
    for k, v in _VK_MAP.items():
        if v == vk:
            if k == "VK_RETURN":
                return "Enter"
            return k.title().replace("Pageup", "PageUp").replace("Pagedown", "PageDown")
    return hex(vk)


def mac_keycode_from_vk(vk: int) -> int | None:
    return _MAC_KEYCODE_FROM_VK.get(int(vk))


def mac_modifier_mask(modifiers: int) -> int:
    # NSEventModifierFlag values
    mask = 0
    if modifiers & MOD_SHIFT:
        mask |= 1 << 17
    if modifiers & MOD_CONTROL:
        mask |= 1 << 18
    if modifiers & MOD_ALT:
        mask |= 1 << 19
    if modifiers & MOD_WIN:
        mask |= 1 << 20
    return mask


def paste_shortcut_label() -> str:
    return "Command+V" if sys.platform == "darwin" else "Ctrl+V"
