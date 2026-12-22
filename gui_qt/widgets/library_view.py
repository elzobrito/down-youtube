"""Cartões e linhas da Biblioteca, pintados somente na área visível."""

from PySide6.QtCore import QLine, QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFontMetrics, QLinearGradient, QPainter, QPen, QPixmap, QTransform,
)
from PySide6.QtWidgets import QListView, QStyle, QStyledItemDelegate

from gui_qt.models.covers import Covers
from gui_qt.models.library import describe

_COLORS = (
    ("#253452", "#5443a9"), ("#234451", "#426ab1"), ("#26564e", "#3e94a4"),
    ("#542838", "#ae4b3e"), ("#45384f", "#a46596"), ("#4a3821", "#a17132"),
)


_VARIANTS = 24


def _fallback(seed, size, ratio):
    """Desenha uma capa de reserva. A onda é decorativa."""
    cover = QPixmap(size * ratio)
    cover.setDevicePixelRatio(ratio)
    cover.fill(Qt.GlobalColor.transparent)
    left, right = _COLORS[seed % len(_COLORS)]
    width, height = size.width(), size.height()
    gradient = QLinearGradient(0, 0, width, height)
    gradient.setColorAt(0, QColor(left))
    gradient.setColorAt(1, QColor(right))
    painter = QPainter(cover)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawRoundedRect(0, 0, width, height, 10, 10)
    pen = QPen(QColor(238, 254, 255, 190), max(1.5, width / 76))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    lines = []
    for i in range(23):
        seed = (1664525 * seed + 1013904223) & 0xffffffff
        h = int(height * (0.06 + (seed >> 24) / 920))
        x = round(width * (.18 + i * .029))
        lines.append(QLine(x, height // 2 - h, x, height // 2 + h))
    painter.drawLines(lines)
    painter.end()
    return cover


def draw_cover(painter, rect, item, provider, covers):
    """O provedor responde na hora, com a imagem pronta ou None. Nada de I/O na pintura."""
    if rect.isEmpty():
        return
    image = provider(item, rect.size()) if provider else None
    if image is None or image.isNull():
        # Poucas variações, só no tamanho em uso: a rolagem não redesenha capas.
        shape = (rect.size(), painter.device().devicePixelRatioF())
        if covers.get("shape") != shape:
            covers.clear()
            covers["shape"] = shape
        seed = item["id"] % _VARIANTS
        if seed not in covers:
            covers[seed] = _fallback(seed, *shape)
        painter.drawPixmap(rect.topLeft(), covers[seed])
        return
    # Usar a imagem como pincel arredonda os cantos sem recorte, que é lento.
    size = image.deviceIndependentSize()
    scale = max(rect.width() / size.width(), rect.height() / size.height())
    brush = QBrush(image)
    brush.setTransform(QTransform(
        scale / image.devicePixelRatio(), 0, 0, scale / image.devicePixelRatio(),
        rect.x() + (rect.width() - size.width() * scale) / 2,
        rect.y() + (rect.height() - size.height() * scale) / 2))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(brush)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.drawRoundedRect(rect, 10, 10)


class LibraryDelegate(QStyledItemDelegate):
    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.cover_provider = None
        self.dark = False
        self.covers = {}

    def sizeHint(self, option, index):
        return self.view.gridSize()

    def paint(self, painter, option, index):
        item = index.data(Qt.ItemDataRole.UserRole)
        if not item:
            return
        title, channel, words, date, clock, lang, used, source = describe(item)
        dark = self.dark
        text = QColor("#f4fbfc" if dark else "#142931")
        accent = QColor("#64e7c5" if dark else "#006a55")
        muted = QColor("#b5cbcf" if dark else "#49616a")
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = option.font

        def label(rect, value, color, size=13, bold=False, align=Qt.AlignmentFlag.AlignLeft):
            font.setPixelSize(size)
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(color)
            short = painter.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, rect.width())
            painter.drawText(rect, align | Qt.AlignmentFlag.AlignVCenter, short)

        flags = QStyle.StateFlag
        selected = option.state & (flags.State_Selected | flags.State_HasFocus)
        cards = self.view.cards
        outer = option.rect.adjusted(1, 1, -5, -5)
        # A lista não tem borda: com o foco nela, é a do cartão que engrossa.
        painter.setPen(QPen(accent, 2 if option.state & flags.State_HasFocus else 1) if selected else Qt.PenStyle.NoPen)
        fill = QColor("#16272b" if dark else "#ffffff")
        if selected or option.state & flags.State_MouseOver:
            fill = QColor("#1b413e" if dark else "#dcf4eb")
        painter.setBrush(fill)
        painter.drawRoundedRect(outer, 12, 12)
        r = outer.adjusted(8, 8, -8, -8)
        if cards:
            cover = r.adjusted(0, 0, 0, -71)
            draw_cover(painter, cover, item, self.cover_provider, self.covers)
            font.setPixelSize(12)
            font.setBold(True)
            wide = QFontMetrics(font).horizontalAdvance(source) + 14
            for badge, value in ((QRect(cover.right()-72, cover.bottom()-27, 66, 22), clock),
                                 (QRect(cover.x()+6, cover.bottom()-27, min(wide, cover.width()-90), 22), source)):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#10202e"))
                painter.drawRoundedRect(badge, 6, 6)
                label(badge, value, QColor("white"), 12, True, Qt.AlignmentFlag.AlignCenter)
            x, y, w = r.x()+3, cover.bottom()+6, r.width()-6
            label(QRect(x, y, w, 22), title, text, 15, True)
            label(QRect(x, y+23, w-42, 20), channel, muted)
            label(QRect(x+w-42, y+23, 42, 20), lang, muted, 12, True, Qt.AlignmentFlag.AlignRight)
            label(QRect(x, y+44, w-72, 20), f"{words}  ·  {date}", muted, 12)
            label(QRect(x+w-72, y+44, 72, 20), used,
                  accent if item.get("is_used") else muted, 12, True, Qt.AlignmentFlag.AlignRight)
        else:
            draw_cover(painter, QRect(r.left()+2, r.top(), 80, r.height()), item, self.cover_provider, self.covers)
            x, y, w = r.x()+96, r.y(), r.width()-102
            label(QRect(x, y, w-100, 23), title, text, 15, True)
            label(QRect(x+w-96, y, 96, 23), used,
                  accent if item.get("is_used") else muted, 13, True, Qt.AlignmentFlag.AlignRight)
            facts = f"{source}   ·   {words}   ·   {date}   ·   {clock}   ·   {lang}"
            font.setPixelSize(12)
            font.setBold(False)
            wide = min(w-100, QFontMetrics(font).horizontalAdvance(facts) + 4)
            label(QRect(x, y+23, w-wide-14, 21), channel, muted)
            label(QRect(x+w-wide, y+23, wide, 21), facts, muted, 12, False, Qt.AlignmentFlag.AlignRight)
        painter.restore()


class LibraryView(QListView):
    more = Signal()
    last = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.cards = True
        self._covers = None
        self.setAccessibleName("Transcrições. Pressione Enter para ver a prévia.")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setWordWrap(False)
        self.delegate = LibraryDelegate(self)
        self.setItemDelegate(self.delegate)
        self.verticalScrollBar().valueChanged.connect(self.check_end)
        self.reflow()

    def showEvent(self, event):
        super().showEvent(event)
        if self.delegate.cover_provider is None:
            self._covers = covers = Covers.of(self.window())
            self.delegate.cover_provider = covers.image
            covers.ready.connect(self.viewport().update)
            self.model().modelReset.connect(covers.recheck)

    def paintEvent(self, event):
        if self._covers is not None:
            self._covers.begin_paint()
        super().paintEvent(event)

    def check_end(self):
        bar = self.verticalScrollBar()
        if bar.maximum() - bar.value() < self.viewport().height() // 2:
            self.more.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_End:
            self.last.emit()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if self.currentIndex().isValid():
                self.activated.emit(self.currentIndex())
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def reflow(self):
        width = max(1, self.viewport().width() - 5)
        columns = max(1, width // 272) if self.cards else 1
        cell = width // columns
        height = min(255, cell // 2 + 85) if self.cards else 68
        self.setGridSize(QSize(cell, height))
        self.verticalScrollBar().setSingleStep(46)
