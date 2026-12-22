"""Topo do Leitor: a capa do vídeo, também desfocada ao fundo, e a escolha da origem do texto."""

from PySide6.QtCore import QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPlainTextEdit, QWidget

from gui_qt.models.covers import Covers
from gui_qt.widgets.controls import push_button
from gui_qt.widgets.library_view import draw_cover
from gui_qt.widgets.preview_card import clock

VEIL = 215  # de 255: o texto continua legível sobre a capa mais clara e a mais escura
COLUMN = 900  # largura confortável de leitura


class Picture(QWidget):
    def __init__(self, header):
        super().__init__(header)
        self.header = header
        self._spare = {}
        self.setAccessibleName("Capa do vídeo")

    def paintEvent(self, event):
        item = self.header.item
        if not item:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        draw_cover(painter, self.rect(), item, lambda *_: self.header.image, self._spare)
        time = clock(item.get("duration_seconds"))
        if time and self.width() > 150:
            font = painter.font()
            font.setPixelSize(12)
            font.setBold(True)
            painter.setFont(font)
            width = painter.fontMetrics().horizontalAdvance(time) + 14
            badge = QRect(self.width() - width - 7, self.height() - 29, width, 22)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#10202e"))
            painter.drawRoundedRect(badge, 6, 6)
            painter.setPen(QColor("white"))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, time)
        painter.end()


class Header(QFrame):
    """Quem usa preenche `side`, ao lado da capa."""

    def __init__(self, side):
        super().__init__()
        self.item = self.image = self._back = self._covers = None
        self.dark = False
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 12, 12, 12)
        row.setSpacing(16)
        self.picture = Picture(self)
        row.addWidget(self.picture, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addLayout(side, 1)
        self._fit()

    def show_item(self, item):
        """`item`: id, video_id e duration_seconds; None esvazia."""
        if item and self._covers is None:
            self._covers = Covers.of(self.window())
            self._covers.ready.connect(self._look)
        self.item = item
        self._look()

    def restyle(self, dark):
        self.dark = dark
        self.update()

    def _look(self):
        image = self._covers.image(self.item) if self.item else None
        if image is not self.image:
            self.image = image
            # Reduzir e ampliar desfoca sem custo por quadro.
            smooth = Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
            self._back = image and image.scaled(QSize(24, 14), *smooth).scaled(QSize(384, 216), *smooth)
        self.picture.update()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        width = 288 if self.width() >= 1000 else 224 if self.width() >= 840 else 128
        self.picture.setFixedSize(width, width * 9 // 16)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        area = QRectF(self.rect())
        shape = QPainterPath()
        shape.addRoundedRect(area, 14, 14)
        panel = QColor("#16272b" if self.dark else "#ffffff")
        painter.fillPath(shape, panel)
        if self._back:
            painter.setClipPath(shape)
            height = area.width() * 9 / 16
            painter.drawPixmap(QRectF(0, (area.height() - height) / 2, area.width(), height), self._back,
                               QRectF(self._back.rect()))
            panel.setAlpha(VEIL)
            painter.fillRect(area, panel)
        painter.end()


class Sources(QWidget):
    """Um botão por origem do texto. O mostrado fica marcado."""

    chosen = Signal(object)

    def __init__(self):
        super().__init__()
        self.buttons = {}
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(7)

    def show_entries(self, entries):
        """entries: [(chave, texto, dica, marcado, disponível)]."""
        focused = next((key for key, button in self.buttons.items() if button.hasFocus()), None)
        old, self.buttons = self.buttons, {}
        for key, text, hint, current, enabled in entries:
            button = old.pop(key, None)
            if button is None:
                button = push_button(text, lambda _=False, key=key: self._choose(key))
                button.setCheckable(True)
            button.setText(text)
            button.setAccessibleName(text)
            button.setToolTip(hint)
            button.setChecked(current)
            button.setEnabled(enabled)
            self._row.addWidget(button)  # também reordena
            button.show()  # o leiaute só mostraria depois, e um botão oculto não recebe o foco
            self.buttons[key] = button
        for button in old.values():
            button.hide()
            button.deleteLater()
        if focused in self.buttons and self.buttons[focused].isEnabled():
            self.buttons[focused].setFocus()

    def _choose(self, key):
        # O clique marca o botão; quem manda na marca é o texto mostrado.
        self.buttons[key].setChecked(not self.buttons[key].isChecked())
        self.chosen.emit(key)


class ReadingText(QPlainTextEdit):
    """Texto em uma coluna central: linhas longas demais cansam."""

    def resizeEvent(self, event):
        side = max(0, (self.contentsRect().width() - self.verticalScrollBar().sizeHint().width() - COLUMN) // 2)
        if self.viewportMargins().left() != side:
            self.setViewportMargins(side, 0, side, 0)
        super().resizeEvent(event)
