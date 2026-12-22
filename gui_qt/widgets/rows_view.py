"""Lista de linhas com título, situação, detalhe e data, pintada só na área visível."""

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate

HEIGHT = 62


class RowsDelegate(QStyledItemDelegate):
    dark = False

    def sizeHint(self, option, index):
        return QSize(0, HEIGHT)

    def paint(self, painter, option, index):
        row = index.data(Qt.ItemDataRole.UserRole)
        if row is None:
            return
        dark = self.dark
        text, muted, accent, danger, held, panel, tint = map(QColor, (
            ("#f4fbfc", "#b5cbcf", "#64e7c5", "#ffacaa", "#ffd28a", "#16272b", "#1b413e") if dark else
            ("#142931", "#49616a", "#006a55", "#a32729", "#7a4b00", "#ffffff", "#dcf4eb")))
        color = {"active": accent, "success": accent, "error": danger, "held": held}.get(row.level, muted)
        flags = QStyle.StateFlag
        selected = option.state & flags.State_Selected
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        outer = option.rect.adjusted(2, 2, -6, -4)
        painter.setPen(QPen(accent, 2) if option.state & flags.State_HasFocus else
                       QPen(accent, 1) if selected else Qt.PenStyle.NoPen)
        painter.setBrush(tint if selected or option.state & flags.State_MouseOver else panel)
        painter.drawRoundedRect(outer, 10, 10)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(QRect(outer.x() + 8, outer.y() + 12, 4, outer.height() - 24), 2, 2)
        font = option.font

        def label(rect, value, tone, size, bold=False, align=Qt.AlignmentFlag.AlignLeft,
                  cut=Qt.TextElideMode.ElideRight):
            font.setPixelSize(size)
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(tone)
            painter.drawText(rect, align | Qt.AlignmentFlag.AlignVCenter,
                             painter.fontMetrics().elidedText(value, cut, rect.width()))

        right = Qt.AlignmentFlag.AlignRight
        box = outer.adjusted(24, 7, -14, -7)
        side = min(230, box.width() // 3)
        left = box.width() - side - 12
        half = box.height() // 2
        label(QRect(box.x(), box.y(), left, half), row.title, text, 15, True, cut=Qt.TextElideMode.ElideMiddle)
        label(QRect(box.x(), box.y() + half, left, half), row.detail, danger if row.level == "error" else muted, 13)
        label(QRect(box.right() - side, box.y(), side, half), row.state, color, 13, True, right)
        label(QRect(box.right() - side, box.y() + half, side, half), row.date, muted, 12, False, right)
        painter.restore()


class RowsView(QListView):
    more = Signal()
    changed = Signal()  # seleção
    menu = Signal(QMenu)  # a página preenche
    dropped = Signal(int)  # linha antes da qual soltar a seleção

    def __init__(self, parent, name, *, many=False, movable=False, shown=3):
        super().__init__(parent)
        self.setObjectName("rows")
        self.setAccessibleName(name)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumHeight(shown * HEIGHT)
        mode = QAbstractItemView.SelectionMode
        self.setSelectionMode(mode.ExtendedSelection if many else mode.SingleSelection)
        self.delegate = RowsDelegate(self)
        self.setItemDelegate(self.delegate)
        self.verticalScrollBar().valueChanged.connect(self.check_end)
        self.verticalScrollBar().setSingleStep(HEIGHT // 2)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_menu)
        if movable:
            self.setDragEnabled(True)
            self.setAcceptDrops(True)
            self.setDropIndicatorShown(True)
            # InternalMove só aceita "mover", e mover faria o Qt apagar as linhas arrastadas.
            self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
            self.setDefaultDropAction(Qt.DropAction.CopyAction)

    def shortcut(self, keys, run):
        """Só vale com o foco na lista: Espaço e Enter também acionam os botões da página."""
        shortcut = QShortcut(QKeySequence(keys), self, run)
        # O PySide6 ignora o contexto passado na criação junto com a função.
        shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)

    def setModel(self, model):
        super().setModel(model)
        self.selectionModel().selectionChanged.connect(lambda *_: self.changed.emit())

    def selected(self):
        """As linhas selecionadas, na ordem da lista."""
        found = sorted(self.selectionModel().selectedIndexes(), key=lambda index: index.row())
        return [index.data(Qt.ItemDataRole.UserRole) for index in found]

    def show_rows(self, rows, total=None):
        """Troca o conteúdo sem perder a seleção, o foco nem a posição."""
        model, bar = self.model(), self.verticalScrollBar()
        ids = [row.id for row in self.selected()]
        current = self.currentIndex().data(Qt.ItemDataRole.UserRole) if self.currentIndex().isValid() else None
        place = bar.value()
        if not model.replace(rows, total):
            if ids:
                self.changed.emit()  # a situação do item selecionado pode ter mudado
            return
        self.select(ids, current.id if current else None)
        bar.setValue(place)
        self.changed.emit()

    def select(self, ids, current=None):
        model = self.model()
        picked = QItemSelection()
        for row in filter(lambda row: row is not None, map(model.find, ids)):
            picked.select(model.index(row), model.index(row))
        flag = QItemSelectionModel.SelectionFlag
        row = model.find(current)
        if row is not None:
            self.selectionModel().setCurrentIndex(model.index(row), flag.NoUpdate)
        self.selectionModel().select(picked, flag.ClearAndSelect)

    def check_end(self):
        bar = self.verticalScrollBar()
        if bar.maximum() - bar.value() < self.viewport().height():
            self.more.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.check_end()

    def _open_menu(self, position):
        index = self.indexAt(position)
        if not index.isValid():
            index = self.currentIndex()
            position = self.visualRect(index).center()
        if not index.isValid():
            return
        if not self.selectionModel().isSelected(index):
            self.setCurrentIndex(index)
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setAccessibleName("Ações do item")
        self.menu.emit(menu)
        menu.popup(self.viewport().mapToGlobal(position))

    def dropEvent(self, event):
        if event.source() is not self:
            event.ignore()
            return
        point = event.position().toPoint()
        index = self.indexAt(point)
        row = self.model().rowCount()
        if index.isValid():
            row = index.row() + (point.y() > self.visualRect(index).center().y())
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.setState(QAbstractItemView.State.NoState)
        self.viewport().update()
        self.dropped.emit(row)
