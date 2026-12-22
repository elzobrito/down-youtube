"""Controles simples usados pela Biblioteca, pelo Leitor e pelos cartões."""

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit, QPushButton, QSizePolicy


def plain_label(text="", name=None, wrap=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setMinimumWidth(0)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    label.setWordWrap(wrap)
    if name:
        label.setObjectName(name)
    return label


def push_button(text, callback, name=None):
    button = QPushButton(text)
    button.setAccessibleName(name or text)
    button.setToolTip(name or text)
    button.setMinimumHeight(36)
    button.clicked.connect(callback)
    return button


class SearchField(QLineEdit):
    """Esc limpa. Enter e Shift+Enter avançam e voltam."""

    step = Signal(bool)  # para trás?

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.step.emit(bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
        super().keyPressEvent(event)


class Choice(QComboBox):
    """Desenha a seta: ao estilizar a borda, o Qt troca a nativa por uma moldura antiga."""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(self.palette().color(self.foregroundRole()), 1.6))
        x, y = self.width() - 16, self.height() // 2
        painter.drawPolyline([QPoint(x - 4, y - 2), QPoint(x, y + 2), QPoint(x + 4, y - 2)])
        painter.end()
