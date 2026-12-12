from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication


THEME_NAMES = {"system": "跟随系统", "light": "灰白", "blue": "雾蓝", "dark": "深色"}

_PALETTES = {
    "light": {
        "surface": "#FFFFFF", "surface_alt": "#F5F7FA", "text": "#1B263B",
        "muted": "#586579", "border": "#D9E0E9", "hover": "#F3F6FA",
        "selection": "#EAF2FF", "accent": "#255CC7", "accent_text": "#FFFFFF",
        "accent_hover": "#1B4FB7", "accent_pressed": "#123F9B",
        "star": "#B46B0C", "online": "#138559", "rule": "#E7EBF1",
        "icon": "#50678B", "tile": "#EEF3FA", "key": "#FFFFFF", "outline": "#B1CBFA",
        "danger": "#B42332", "danger_bg": "#FFF0F1", "disabled": "#8592A5",
    },
    "blue": {
        "surface": "#F6FAFF", "surface_alt": "#EAF1FA", "text": "#1C324D",
        "muted": "#4E647C", "border": "#CDDBED", "hover": "#EAF2FC",
        "selection": "#DFECFC", "accent": "#245A9F", "accent_text": "#FFFFFF",
        "accent_hover": "#1C4C8E", "accent_pressed": "#173E73",
        "star": "#A9610C", "online": "#137C65", "rule": "#DDE7F4",
        "icon": "#40628B", "tile": "#E6EFFA", "key": "#FFFFFF", "outline": "#ADC9EB",
        "danger": "#B42332", "danger_bg": "#FFF0F1", "disabled": "#7D8FA6",
    },
    "dark": {
        "surface": "#191F2A", "surface_alt": "#242D3B", "text": "#F0F4FA",
        "muted": "#B2BFD2", "border": "#39475D", "hover": "#232D3D",
        "selection": "#223956", "accent": "#95BEFF", "accent_text": "#102447",
        "accent_hover": "#B0CFFF", "accent_pressed": "#7BACFA",
        "star": "#F2BD60", "online": "#59D29F", "rule": "#2D394A",
        "icon": "#B3C9ED", "tile": "#263449", "key": "#273448", "outline": "#466593",
        "danger": "#FFAFB7", "danger_bg": "#493038", "disabled": "#8993A1",
    },
}


def normalize_theme(mode: object) -> str:
    return mode if isinstance(mode, str) and mode in THEME_NAMES else "system"


def _system_dark() -> bool:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None:
        scheme = app.styleHints().colorScheme()
        if scheme != Qt.ColorScheme.Unknown:
            return scheme == Qt.ColorScheme.Dark
    if sys.platform == "win32":
        # Older Qt/Windows combinations may not report a color scheme.
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
        except OSError:
            pass
    return False


def theme_colors(mode: str = "system") -> dict[str, str]:
    mode = normalize_theme(mode)
    if mode == "system":
        mode = "dark" if _system_dark() else "light"
    return dict(_PALETTES[mode])

def apply_application_theme(app: QApplication, mode: str) -> None:
    from PySide6.QtGui import QColor, QPalette

    colors = theme_colors(mode)
    palette = QPalette()
    roles = {
        QPalette.Window: "surface", QPalette.WindowText: "text",
        QPalette.Base: "surface", QPalette.AlternateBase: "surface_alt",
        QPalette.Text: "text", QPalette.Button: "surface_alt",
        QPalette.ButtonText: "text", QPalette.ToolTipBase: "surface_alt",
        QPalette.ToolTipText: "text", QPalette.Highlight: "accent",
        QPalette.HighlightedText: "accent_text", QPalette.Link: "accent",
        QPalette.PlaceholderText: "muted", QPalette.Mid: "border",
        QPalette.Light: "surface_alt", QPalette.Dark: "border",
    }
    for role, token in roles.items():
        palette.setColor(role, QColor(colors[token]))
    for role in (QPalette.Text, QPalette.WindowText, QPalette.ButtonText):
        palette.setColor(QPalette.Disabled, role, QColor(colors["disabled"]))
    app.setPalette(palette)
    app.setProperty("cliphistTheme", normalize_theme(mode))
    # Native Windows menu painting can otherwise ignore a custom dark palette.
    app.setStyleSheet(f"""
        QMenu {{ background: {colors['surface']}; color: {colors['text']};
            border: 1px solid {colors['border']}; padding: 6px; }}
        QMenu::item {{ padding: 8px 24px; border-radius: 4px; }}
        QMenu::item:selected {{ background: {colors['selection']}; color: {colors['text']}; }}
        QMenu::item:disabled {{ color: {colors['disabled']}; }}
        QMenu::separator {{ height: 1px; background: {colors['border']}; margin: 5px; }}
        QToolTip {{ background: {colors['surface_alt']}; color: {colors['text']};
            border: 1px solid {colors['border']}; padding: 5px 8px; }}
    """)


def dialog_styles(mode: str = "system") -> str:
    c = theme_colors(mode)
    icons = (Path(__file__).resolve().parent.parent / "assets" / "ui").as_posix()
    return f"""
        QWidget {{ color: {c['text']}; font-family: "Microsoft YaHei"; font-size: 14px; }}
        QDialog {{ background: {c['surface']}; }}
        QDialog[frameless="true"] {{ background: transparent; }}
        #settingsCard, #helpCard {{ background: {c['surface']};
            border: 1px solid {c['border']}; border-radius: 14px; }}
        QLabel, QCheckBox {{ color: {c['text']}; background: transparent; }}
        #settingsTitle, #helpTitle {{ font-size: 18px; font-weight: 600; }}
        #settingsSection {{ font-weight: 600; font-size: 15px; }}
        #error {{ color: {c['danger']}; font-size: 13px; }}
        #settingsRule {{ background: {c['rule']}; border: 0; }}
        #settingsHint, #helpFooter, #helpVer {{ color: {c['muted']}; font-size: 12px; }}
        QScrollArea, #settingsContent, #helpContent {{ background: {c['surface']}; border: 0; }}
        QLineEdit, QSpinBox, QComboBox, QKeySequenceEdit, QPlainTextEdit {{
            color: {c['text']}; background: {c['surface_alt']};
            border: 1px solid {c['border']}; border-radius: 8px;
            padding: 7px 10px; selection-background-color: {c['accent']};
            placeholder-text-color: {c['muted']};
            selection-color: {c['accent_text']}; }}
        QKeySequenceEdit {{ padding: 0; border: 0; background: transparent; }}
        QComboBox QLineEdit {{ padding: 0; border: 0; background: transparent; }}
        QComboBox::drop-down {{ border: 0; width: 30px; }}
        QComboBox::down-arrow, QSpinBox::down-arrow {{ image: url("{icons}/chevron-down.svg"); width: 15px; height: 15px; }}
        QSpinBox::up-arrow {{ image: url("{icons}/chevron-up.svg"); width: 15px; height: 15px; }}
        QSpinBox::up-button, QSpinBox::down-button {{ border: 0; width: 30px; }}
        QSpinBox::up-button:hover, QSpinBox::down-button:hover {{ background: {c['selection']}; }}
        QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QKeySequenceEdit:focus,
        QPlainTextEdit:focus {{ border-color: {c['accent']}; background: {c['key']}; }}
        QComboBox QAbstractItemView {{ color: {c['text']}; background: {c['surface']};
            selection-background-color: {c['selection']}; selection-color: {c['text']};
            border: 1px solid {c['border']}; padding: 4px; }}
        QCheckBox {{ spacing: 9px; padding: 3px 0; border: 1px solid transparent; }}
        QCheckBox:focus {{ border-color: {c['accent']}; border-radius: 5px; }}
        QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid {c['muted']};
            border-radius: 5px; background: {c['surface_alt']}; }}
        QCheckBox::indicator:hover {{ border-color: {c['accent']}; background: {c['selection']}; }}
        QCheckBox::indicator:checked {{ image: url("{icons}/check.svg");
            background: {_PALETTES['light']['accent']}; border-color: {c['accent']}; }}
        QPushButton, QToolButton {{ color: {c['text']}; background: {c['surface_alt']};
            border: 1px solid {c['border']}; border-radius: 8px; padding: 7px 14px; }}
        QPushButton:hover, QToolButton:hover {{ background: {c['hover']}; }}
        QPushButton:focus, QToolButton:focus {{ border-color: {c['accent']}; }}
        QPushButton:pressed, QToolButton:pressed {{ background: {c['selection']}; }}
        QPushButton:disabled, QToolButton:disabled {{ color: {c['disabled']}; }}
        #settingsBtnPrimary {{ color: {c['accent_text']}; background: {c['accent']};
            border-color: {c['accent']}; font-weight: 600; }}
        #settingsBtnPrimary:hover {{ background: {c['accent_hover']}; }}
        #settingsBtnPrimary:pressed {{ background: {c['accent_pressed']}; }}
        #settingsBtnPrimary:focus {{ border-color: {c['text']}; }}
        #settingsAdvanced {{ background: transparent; border: 1px solid transparent;
            font-weight: 600; color: {c['accent']}; padding: 6px 2px; }}
        #settingsAdvanced:hover {{ background: {c['hover']}; }}
        #settingsAdvanced:focus {{ border-color: {c['accent']}; }}
        #btnWinControl {{ background: transparent; border: 1px solid transparent; padding: 0; }}
        #btnWinControl:hover {{ background: {c['hover']}; }}
        #helpSection {{ background: {c['surface_alt']}; border: 0; border-radius: 8px; }}
        #helpIcon {{ background: {c['selection']}; border-radius: 8px; }}
        #helpSectionTitle, #helpTerm {{ color: {c['text']}; font-weight: 600; }}
        #helpDesc {{ color: {c['text']}; }}
        #helpSep {{ background: {c['border']}; max-height: 1px; border: 0; }}
        QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
        QScrollBar::handle:vertical {{ background: {c['border']}; border-radius: 3px; min-height: 24px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    """
