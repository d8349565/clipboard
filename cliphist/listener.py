"""Platform clipboard listener and shared event types."""
from __future__ import annotations

import sys

if sys.platform == "darwin":
    from .mac_listener import (
        WM_APP_SHOW_PANEL,
        ClipboardListener,
        HotkeyEvent,
        ShowPanelEvent,
    )
else:
    from .win_listener import (
        WM_APP_SHOW_PANEL,
        ClipboardListener,
        HotkeyEvent,
        ShowPanelEvent,
    )

__all__ = [
    "ClipboardListener",
    "HotkeyEvent",
    "ShowPanelEvent",
    "WM_APP_SHOW_PANEL",
]
