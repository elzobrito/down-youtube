"""Faixa de entrada: a onda fica ao lado do título, longe dos botões."""

from math import sin

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QCheckBox, QFrame, QStyle, QStyleOptionButton


class Hero(QFrame):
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
            x, half = self.width() - 26 - i * 9, int(2 + (31 - i) * .55 * abs(sin(i * .34) * sin(i * .48)))
            painter.setPen(QPen(QColor(98, 231, 197, 110 - 3 * i), 4, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap))
            painter.drawLine(x, 34 - half, x, 34 + half)
        painter.end()


class Check(QCheckBox):
    """Desenha a marca: ao estilizar a caixa, o Qt deixa de desenhar a nativa."""

    mark = "#ffffff"

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.isChecked():
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        box = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(self.mark), 2))
        c = box.center()
        painter.drawPolyline([c + QPoint(-4, 1), c + QPoint(-1, 4), c + QPoint(5, -3)])
        painter.end()
