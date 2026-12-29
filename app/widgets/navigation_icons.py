"""Small line icons. Render at the requested scale and follow the live Qt palette."""
from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QIcon, QIconEngine, QPainter, QPalette, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QApplication


_PATHS = {
    "Pulpit": "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
    "Księgowość": "M5 3h14v18H5z M8 6h8v3H8z M8 13h1m3 0h1m3 0h.1 M8 17h1m3 0h1m3 0h.1",
    "Kadry": "M4 7h16q1 0 1 1v11q0 1-1 1H4q-1 0-1-1V8q0-1 1-1 M8 7V4h8v3 M3 11q9 5 18 0 M12 13v2",
    "Klienci": "M2 20v-1a6 5 0 0 1 6-5h1a6 5 0 0 1 6 5v1 M12 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0 M16 4a3.5 3.5 0 0 1 0 7 M17 14q5 1 5 6",
    "E-mail": "M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2 M3 7l9 6 9-6",
    "Czat": "M6 4h12q3 0 3 3v8q0 3-3 3H9l-6 4V7q0-3 3-3 M7 9h10m-10 4h6",
    "Faktury": "M5 3h14v18l-3.5-2-3.5 2-3.5-2L5 21z M9 7h6m-6 4h6m-6 4h3",
    "Raporty": "M3 3v18h18 M8 16v-5m5 5V5m5 11V8",
    "Zadania": "M19 11v9H4V5h10 M8 11l4 4L22 4",
    "Kalendarz": "M3 6h18v15H3z M7 3v5m10-5v5 M3 11h18 M8 15h1m3 0h1m3 0h1",
    "Ustawienia": "M3 6h3m5 0h10 M3 12h10m5 0h3 M3 18h3m5 0h10 M6 4h5v4H6z M13 10h5v4h-5z M6 16h5v4H6z",
    "Odśwież": "M21 4v6h-6 M3 20v-6h6 M21 10A9.3 9.3 0 0 0 4 7 M3 14a9.3 9.3 0 0 0 17 3",
}


class _LineIcon(QIconEngine):
    def __init__(self, name, role):
        super().__init__()
        self.name, self.role = name, role
        self._renderer = None
        self._color = None

    def clone(self):
        return _LineIcon(self.name, self.role)

    def pixmap(self, size, mode, state):
        result = QPixmap(size)
        result.fill(Qt.GlobalColor.transparent)
        with QPainter(result) as painter:
            self.paint(painter, result.rect(), mode, state)
        return result

    def paint(self, painter, rect, mode, state):
        role = QPalette.ColorRole.HighlightedText if mode == QIcon.Mode.Selected else self.role
        color = QApplication.palette().color(role).name()
        if self._color != color:
            svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
                   f'<path fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
                   f'stroke-linejoin="round" d="{_PATHS[self.name]}"/></svg>')
            self._renderer = QSvgRenderer(svg.encode())
            self._color = color
        self._renderer.render(painter, QRectF(rect))


def navigation_icon(name, role=QPalette.ColorRole.Text):
    return QIcon(_LineIcon(name, role))
