"""Per-user Windows File Explorer context menu entry for one-click Xiaomi Share."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from .autostart import _launch_command

_SHELL_KEY_PATH = r"Software\Classes\*\shell\ClipHistMiShare"
_COMMAND_KEY_PATH = _SHELL_KEY_PATH + r"\command"
_DEFAULT_LABEL = "用小米互传发送到手机"


def menu_label_for_device(device_name: str = "") -> str:
    name = (device_name or "").strip()
    if name:
        short = name if len(name) <= 16 else name[:15].rstrip() + "…"
        # Escape '&' as '&&' so Windows menu rendering does not treat it as an accelerator key.
        short = short.replace("&", "&&")
        return f"用小米互传发给 {short}"
    return _DEFAULT_LABEL


def build_shell_menu_command() -> str:
    """Return the Explorer shell command string invoking ClipHist with --send-file."""
    launcher, arguments, _ = _launch_command()
    if arguments:
        return f'"{launcher}" {arguments} --send-file "%1"'
    return f'"{launcher}" --send-file "%1"'


def _icon_location() -> str:
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return f'"{exe_path}",0'
    project_root = Path(__file__).resolve().parent.parent
    icon_path = project_root / "assets" / "icon.ico"
    if icon_path.is_file():
        return f'"{icon_path}",0'
    return ""


def is_shell_menu_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _COMMAND_KEY_PATH, 0, winreg.KEY_READ):
            return True
    except OSError:
        return False


def set_shell_menu_enabled(enabled: bool, *, device_name: str = "") -> None:
    if os.name != "nt":
        return
    import winreg

    if not enabled:
        for subkey in (_COMMAND_KEY_PATH, _SHELL_KEY_PATH):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
            except FileNotFoundError:
                continue
        return

    command = build_shell_menu_command()
    label = menu_label_for_device(device_name)
    icon = _icon_location()

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _SHELL_KEY_PATH, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
        winreg.SetValueEx(key, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
        if icon:
            winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon)

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _COMMAND_KEY_PATH, 0, winreg.KEY_WRITE) as cmd_key:
        winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, command)


def update_shell_menu_label(device_name: str) -> None:
    """Refresh only the display label when the Explorer menu is already enabled."""
    if os.name != "nt" or not is_shell_menu_enabled():
        return
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SHELL_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, menu_label_for_device(device_name))
    except OSError:
        pass
