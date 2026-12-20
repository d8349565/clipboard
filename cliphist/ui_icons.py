"""Local Lucide icons, cached per theme and display scale. See assets/ui/LICENSE.lucide."""
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


_ICONS = {
    "text": "file-text", "files": "files", "link": "link", "image": "image",
    "html": "file-code", "rtf": "file-type", "star": "star",
    "clipboard": "clipboard-list", "history": "history", "prompt": "sparkles", "pin": "pin",
    "search": "search", "pause": "pause", "play": "play", "settings": "settings",
    "close": "x", "more": "ellipsis", "plus": "plus", "filter": "list-filter",
    "category": "tags", "edit": "square-pen", "write": "feather", "code": "code-xml",
    "work": "briefcase-business", "translate": "languages", "eye": "eye", "enter": "corner-down-left",
    "keyboard": "keyboard", "left": "chevron-left", "right": "chevron-right",
    "help": "book-open", "palette": "palette", "database": "database",
    "dims": "panels-top-left",
}
_ASSETS = Path(__file__).resolve().parent.parent / "assets" / "ui"


def app_logo(size: int, dpr: float) -> QPixmap:
    target = max(1, round(size * dpr))
    for name in ("icon.png", "icon.ico"):
        image = QImage(str(_ASSETS.parent / name))
        if image.isNull():
            continue
        scaled = image.scaled(target, target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        pixmap = QPixmap.fromImage(scaled)
        pixmap.setDevicePixelRatio(dpr)
        return pixmap
    return QPixmap()


def control_icon(kind: str, color: str) -> QIcon:
    return QIcon(type_icon(kind, color, 20, 2.0))


@lru_cache(maxsize=128)
def type_icon(kind: str, color: str, size: int, dpr: float, filled: bool = False) -> QPixmap:
    source = (_ASSETS / (_ICONS.get(kind, "file-text") + ".svg")).read_text(encoding="utf-8")
    source = source.replace("currentColor", color)
    if filled:
        source = source.replace('fill="none"', f'fill="{color}"')
    pixmap = QPixmap(round(size * dpr), round(size * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.transparent)
    renderer = QSvgRenderer(source.encode("utf-8"))
    painter = QPainter(pixmap)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pixmap
