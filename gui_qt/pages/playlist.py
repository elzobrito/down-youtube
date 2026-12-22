"""Escolha dos vídeos de uma lista. Só mostra e devolve: quem abre a janela enfileira."""

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QLabel, QLineEdit, QListView, QStyle, QStyledItemDelegate, QVBoxLayout,
)

from gui_qt.widgets.job_card import action, plain
from gui_qt.widgets.preview_card import clock, total_time

HEIGHT = 50


class VideosModel(QAbstractListModel):
    changed = Signal()

    def __init__(self, items, parent=None):
        super().__init__(parent)
        self.items = items
        self.marked = [not item.blocked for item in items]
        self.rows = list(range(len(items)))  # posições visíveis com o filtro

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        place = self.rows[index.row()]
        item = self.items[place]
        if role == Qt.ItemDataRole.UserRole:
            return place + 1, item, self.marked[place]
        if role == Qt.ItemDataRole.CheckStateRole and not item.blocked:
            return Qt.CheckState.Checked if self.marked[place] else Qt.CheckState.Unchecked
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole, Qt.ItemDataRole.ToolTipRole):
            return ", ".join(filter(None, (item.title, item.channel, clock(item.duration) or "sem duração informada",
                                           item.blocked)))
        return None

    def flags(self, index):
        return super().flags(index) | Qt.ItemFlag.ItemIsUserCheckable

    def mark(self, rows, value):
        rows = [row for row in rows if not self.items[self.rows[row]].blocked]
        if not rows:
            return
        for row in rows:
            self.marked[self.rows[row]] = value
        self.dataChanged.emit(self.index(min(rows)), self.index(max(rows)))
        self.changed.emit()

    def is_marked(self, row):
        return self.marked[self.rows[row]]

    def filter(self, text):
        words = text.casefold().split()
        self.beginResetModel()
        self.rows = [i for i, item in enumerate(self.items)
                     if all(word in f"{item.title} {item.channel or ''}".casefold() for word in words)]
        self.endResetModel()

    def chosen(self):
        return [item for item, marked in zip(self.items, self.marked) if marked]


class VideoRow(QStyledItemDelegate):
    dark = False

    def sizeHint(self, option, index):
        return QSize(0, HEIGHT)

    def paint(self, painter, option, index):
        number, item, marked = index.data(Qt.ItemDataRole.UserRole)
        text, muted, accent, danger, panel, tint = map(QColor, (
            ("#f4fbfc", "#b5cbcf", "#64e7c5", "#ffacaa", "#16272b", "#1b413e") if self.dark else
            ("#142931", "#49616a", "#006a55", "#a32729", "#ffffff", "#dcf4eb")))
        flags = QStyle.StateFlag
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        outer = option.rect.adjusted(2, 1, -4, -1)
        painter.setPen(QPen(accent, 2) if option.state & flags.State_HasFocus else Qt.PenStyle.NoPen)
        painter.setBrush(tint if option.state & flags.State_MouseOver and not item.blocked else panel)
        painter.drawRoundedRect(outer, 8, 8)
        box = QRect(outer.x() + 12, outer.center().y() - 8, 17, 17)
        if not item.blocked:
            painter.setPen(QPen(accent if marked else muted, 1.5))
            painter.setBrush(accent if marked else Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(box, 4, 4)
            if marked:
                painter.setPen(QPen(panel, 2))
                c = box.center()
                painter.drawLine(c.x() - 4, c.y() + 1, c.x() - 1, c.y() + 4)
                painter.drawLine(c.x() - 1, c.y() + 4, c.x() + 5, c.y() - 3)
        font = option.font

        def label(rect, value, tone, size, bold=False, align=Qt.AlignmentFlag.AlignLeft):
            font.setPixelSize(size)
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(tone)
            painter.drawText(rect, align | Qt.AlignmentFlag.AlignVCenter,
                             painter.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, rect.width()))

        area = outer.adjusted(40, 4, -14, -4)
        label(QRect(area.x(), area.y(), 40, area.height()), str(number), muted, 13)
        words = QRect(area.x() + 44, area.y(), area.width() - 44 - 110, area.height())
        half = words.height() // 2
        below = item.blocked[:1].upper() + item.blocked[1:] if item.blocked else item.channel
        label(words if not below else words.adjusted(0, 0, 0, -half), item.title, muted if item.blocked else text, 14, True)
        if below:
            label(words.adjusted(0, half, 0, 0), below, danger if item.blocked else muted, 12)
        label(QRect(area.right() - 104, area.y(), 104, area.height()), clock(item.duration) or "sem duração",
              muted, 13 if item.duration else 12, align=Qt.AlignmentFlag.AlignRight)
        painter.restore()


class VideosView(QListView):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("rows")
        self.setAccessibleName("Vídeos da lista. Espaço marca e desmarca.")
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.verticalScrollBar().setSingleStep(HEIGHT // 2)
        self.delegate = VideoRow(self)
        self.setItemDelegate(self.delegate)
        self._last = None  # última linha marcada: início do intervalo com Shift

    def toggle(self, row, whole_range):
        model = self.model()
        if whole_range and self._last is not None and self._last < model.rowCount():
            low, high = sorted((self._last, row))
            model.mark(range(low, high + 1), model.is_marked(self._last))
        else:
            model.mark([row], not model.is_marked(row))
            self._last = row

    def reset(self):
        super().reset()
        self._last = None

    def mousePressEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and index.isValid():
            self.setCurrentIndex(index)
            self.toggle(index.row(), event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

    def mouseDoubleClickEvent(self, event):
        self.mousePressEvent(event)  # dois cliques rápidos são duas marcações

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Space and self.currentIndex().isValid():
            self.toggle(self.currentIndex().row(), event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        else:
            super().keyPressEvent(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if not self.currentIndex().isValid() and self.model().rowCount():
            self.setCurrentIndex(self.model().index(0))


class Filter(QLineEdit):
    """Enter e a seta para baixo levam à lista, em vez de confirmar a janela."""

    def __init__(self, view):
        super().__init__()
        self.view = view
        self.setPlaceholderText("Filtrar por título ou canal")
        self.setAccessibleName("Filtrar os vídeos da lista")
        self.setClearButtonEnabled(True)
        self.setMinimumHeight(34)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Down):
            self.view.setFocus()
        else:
            super().keyPressEvent(event)


class PlaylistDialog(QDialog):
    chosen = Signal(list, bool)  # os itens, na ordem da lista, e se é para transcrever agora

    def __init__(self, parent, items, title, dark):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("background")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setWindowTitle("Escolher vídeos")
        self.resize(min(860, parent.window().width() - 60), min(680, parent.window().height() - 40))
        self.model = VideosModel(items, self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        head = plain("listTitle", wrap=True)
        head.setText(title[:160])
        layout.addWidget(head)
        blocked = [item.blocked for item in items if item.blocked]
        if blocked:
            repeated = sum(reason.startswith("repetido") for reason in blocked)
            away = len(blocked) - repeated
            parts = [f"{repeated} {'repetido' if repeated == 1 else 'repetidos'}"] if repeated else []
            parts += [f"{away} {'indisponível' if away == 1 else 'indisponíveis'}"] if away else []
            left = QLabel(f"{' e '.join(parts)} {'fica' if len(blocked) == 1 else 'ficam'} de fora.")
            left.setObjectName("muted")
            layout.addWidget(left)
        self.view = VideosView(self)
        self.view.setModel(self.model)
        self.view.delegate.dark = dark
        tools = QHBoxLayout()
        self.filter = Filter(self.view)
        self.filter.textChanged.connect(self._filter)
        self.all = action("Marcar todos", lambda: self._mark(True), "Marcar todos os vídeos que aparecem na lista")
        self.none = action("Desmarcar todos", lambda: self._mark(False), "Desmarcar todos os vídeos que aparecem na lista")
        tools.addWidget(self.filter, 1)
        tools.addWidget(self.all)
        tools.addWidget(self.none)
        layout.addLayout(tools)
        layout.addWidget(self.view, 1)
        self.count = plain("count", wrap=True)
        layout.addWidget(self.count)
        end = QHBoxLayout()
        end.addStretch()
        self.cancel = action("Cancelar", self.reject)
        self.later = action("Pôr na fila", lambda: self._finish(False), "Guardar os escolhidos na fila sem iniciar")
        self.start = action("Transcrever", lambda: self._finish(True), "Transcrever os escolhidos agora")
        self.start.setObjectName("start")
        for button in (self.cancel, self.later, self.start):
            button.setMinimumHeight(40)
            end.addWidget(button)
        layout.addLayout(end)
        for button in (self.all, self.none, self.cancel, self.later, self.start):
            button.setAutoDefault(False)  # Enter no filtro não pode transcrever
        self.model.changed.connect(self._counted)
        self._counted()
        self._style(dark)
        self.view.setFocus()

    def _style(self, dark):
        panel, line, text, muted, accent, tint = (
            ("#16272b", "#40585b", "#f4fbfc", "#b5cbcf", "#64e7c5", "#1b413e") if dark else
            ("#ffffff", "#cfdfdc", "#142931", "#465e64", "#006a55", "#dcf4eb"))
        self.setStyleSheet(f"""
            #listTitle {{ font-size: 18px; font-weight: 700; }}
            #muted {{ color: {muted}; font-size: 13px; }}
            #count {{ font-size: 14px; font-weight: 600; }}
            QLineEdit {{ background: {panel}; color: {text}; border: 1px solid {line}; border-radius: 8px;
                padding: 4px 10px; font-size: 14px; }}
            QListView {{ background: transparent; border: none; }}
            QPushButton {{ border: 1px solid {line}; border-radius: 8px; background: {panel}; color: {text};
                padding: 4px 14px; font-size: 14px; text-align: center; }}
            QPushButton:hover {{ background: {tint}; color: {accent}; }}
            QPushButton:disabled {{ color: {muted}; }}
            QPushButton#start {{ background: #64e7c5; color: #0c2722; border: 2px solid transparent; font-weight: 700; }}
            QPushButton#start:hover {{ background: #8af0d6; }}
            QPushButton#start:disabled {{ background: #3f7a6d; color: #c5ddd7; }}
            QPushButton:focus, QPushButton#start:focus, QLineEdit:focus {{ border: 2px solid {accent}; }}
            QScrollBar:vertical {{ border: none; background: transparent; width: 10px; }}
            QScrollBar::handle:vertical {{ background: {line}; border-radius: 5px; min-height: 30px; }}
            QScrollBar::handle:vertical:hover {{ background: {muted}; }}
            QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
        """)

    def _filter(self, text):
        self.model.filter(text)
        self._counted()

    def _mark(self, value):
        self.model.mark(range(self.model.rowCount()), value)

    def _counted(self):
        chosen = self.model.chosen()
        free = sum(not item.blocked for item in self.model.items)
        text = f"{len(chosen)} de {free} escolhidos"
        if chosen:
            text += f" · {total_time(chosen)}"
        hidden = len(self.model.items) - len(self.model.rows)
        if hidden:
            text += f" · {hidden} {'oculto' if hidden == 1 else 'ocultos'} pelo filtro"
        self.count.setText(text)
        for button in (self.start, self.later):
            button.setEnabled(bool(chosen))

    def _finish(self, start):
        self.chosen.emit(self.model.chosen(), start)
        self.accept()
