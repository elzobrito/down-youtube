"""Cores compartilhadas com as preferências de tema do Tkinter."""

from math import sin

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPalette, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QFrame

LIGHT = "Light (Custom)"
DARK = "Dark (Custom)"

_PATHS = {
    "download": "M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4",
    "convert": "M3 8h17l-5-5m6 13H4l5 5",
    "queue": "M3 5h18M3 12h10M3 19h6m6-5 6 4-6 4z",
    "library": "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
    "history": "M3 4v6h6M3 10a9 9 0 1 1 1 7M12 7v6l4 2",
    "settings": "M3 7h4m5 0h9M3 17h10m5 0h3M7 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0"
                "M13 17a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0",
    "moon": "M20 14A9 9 0 0 1 10 3a9 9 0 1 0 10 11Z",
    "sun": "M7 12a5 5 0 1 0 10 0 5 5 0 1 0-10 0M12 1v2m0 18v2M1 12h2m18 0h2"
           "M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2",
}


def icon(name, color):
    path = _PATHS.get(name, _PATHS["library"])
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{path}" stroke="{color}" stroke-width="2" fill="none" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    return QIcon(pixmap)


def apply(window, theme):
    if theme == DARK:
        bg, panel, line = "#101c1e", "#16272b", "#304449"
        text, muted, accent, tint = "#f4fbfc", "#b5cbcf", "#64e7c5", "#1b413e"
    else:
        bg, panel, line = "#f4f7f6", "#ffffff", "#dce7e5"
        text, muted, accent, tint = "#142931", "#465e64", "#006a55", "#dcf4eb"
    palette = QPalette()
    for role, color in (
        ("Window", bg), ("Base", panel), ("Button", panel), ("WindowText", text),
        ("Text", text), ("ButtonText", text), ("Highlight", accent),
        ("HighlightedText", panel), ("PlaceholderText", muted),
    ):
        palette.setColor(QPalette.ColorRole[role], QColor(color))
    window.setPalette(palette)
    window.setStyleSheet(f"""
        QWidget {{ font-size: 15px; color: {text}; }}
        #background, QMessageBox {{ background: {bg}; }}
        QLineEdit, QTextEdit, QPlainTextEdit {{ background: {panel}; }}
        #sidebar {{ background: {panel}; border-right: 1px solid {line}; }}
        #brand {{ font-size: 18px; font-weight: 800; }}
        #heading {{ font-size: 28px; font-weight: 800; }}
        #notice {{ color: white; font-size: 18px; font-weight: 600; }}
        QPushButton {{ color: {muted}; background: transparent; text-align: left;
            padding: 4px 12px; border: 2px solid transparent; border-radius: 9px; }}
        QPushButton:hover {{ background: {bg}; color: {text}; }}
        QPushButton:checked {{ background: {tint}; color: {accent}; font-weight: bold; }}
        QPushButton:focus, QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus
            {{ border: 2px solid {accent}; }}
        QPushButton#about {{ background: {panel}; color: {accent}; }}
        QMenu {{ background: {panel}; color: {text}; padding: 5px; border: 1px solid {line}; }}
        QMenu::item {{ padding: 6px 16px; }}
        QMenu::item:selected {{ background: {tint}; color: {accent}; }}
        QMenu::item:disabled {{ color: {muted}; }}
    """)
    for name, button in window.buttons.items():
        button.setIcon(icon(window.pages[name].icon, accent if button.isChecked() else muted))
    window.toggle.setIcon(icon("sun" if theme == DARK else "moon", muted))


class Banner(QFrame):
    """Faixa gráfica estática, sem sugerir progresso ou áudio real."""

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        gradient = QLinearGradient(0, 0, self.width(), self.height())
        gradient.setColorAt(0, QColor("#12272d"))
        gradient.setColorAt(1, QColor("#09584b"))
        painter.setBrush(gradient)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(self.rect(), 16, 16)
        for i in range(32):
            x = self.width() - 18 - i * 9
            h = int(2 + (31 - i) * abs(sin(i * .34) * sin(i * .48)))
            painter.setPen(QPen(QColor(98, 231, 197, 110 - 3 * i), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(x, self.height() // 2 - h, x, self.height() // 2 + h)
        painter.end()
