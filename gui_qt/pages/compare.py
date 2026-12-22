"""Comparação de duas versões do texto, lado a lado, aberta pelo Leitor."""

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor, QShortcut, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument, QTextLength, QTextOption,
    QTextTableFormat,
)
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QTextEdit, QVBoxLayout, QWidget

from app import comparison
from gui_qt.models.library import number, source_name
from gui_qt.widgets.controls import plain_label, push_button


def build(rows, colors):
    """Documento com um par de trechos por tabela, e o lugar de cada diferença: {número: [(início, fim)]}.

    Uma tabela só, com o texto de um podcast, prende a janela por segundos ao aparecer; separadas, o Qt as
    distribui aos poucos.
    """
    text, mark, ink = map(QColor, colors)
    document = QTextDocument()
    document.setUndoRedoEnabled(False)
    document.setDocumentMargin(4)
    half = QTextLength(QTextLength.Type.PercentageLength, 50)
    shape = QTextTableFormat()
    shape.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
    shape.setColumnWidthConstraints([half, half])
    shape.setBorder(0)
    shape.setCellPadding(8)
    shape.setCellSpacing(0)
    plain, marked = QTextCharFormat(), QTextCharFormat()
    plain.setForeground(text)
    marked.setForeground(ink)
    marked.setBackground(mark)
    thin = QTextBlockFormat()
    thin.setLineHeight(2, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
    places = {}
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    cursor.setBlockFormat(thin)
    for row in rows:
        cursor.movePosition(QTextCursor.MoveOperation.End)
        table = cursor.insertTable(1, 2, shape)
        for column, pieces in enumerate(row):
            cell = table.cellAt(0, column).firstCursorPosition()
            cell.setBlockFormat(QTextBlockFormat())
            for n, (words, difference) in enumerate(pieces):
                if n:
                    cell.insertText(" ", plain)
                start = cell.position()
                cell.insertText(words, plain if difference is None else marked)
                if difference is not None:
                    places.setdefault(difference, []).append((start, cell.position()))
    cursor.endEditBlock()
    return document, places


class Compare(QWidget):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.bridge = page.bridge
        self.tid = self.other = self.data = None
        self.places = {}
        self.at = None  # diferença mostrada
        self._colors = ("#142931", "#ffe58a", "#142931")
        self._current = ("#b45309", "#ffffff")
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(7)
        self.back = push_button("Voltar", lambda: self.page.show_reader(False), "Voltar ao texto")
        self.title = plain_label(name="previewTitle")
        head.addWidget(self.back)
        head.addWidget(self.title, 1)
        layout.addLayout(head)

        line = QHBoxLayout()
        line.setSpacing(7)
        self.summary = plain_label(name="totals")
        self.count = plain_label()
        self.count.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.count.setFixedWidth(130)
        self.count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.previous = push_button("↑", lambda: self.step(-1), "Diferença anterior (Shift+F3)")
        self.next = push_button("↓", lambda: self.step(1), "Próxima diferença (F3)")
        line.addWidget(self.summary, 1)
        for widget in (self.count, self.previous, self.next):
            line.addWidget(widget)
        layout.addLayout(line)

        names = QHBoxLayout()
        names.setSpacing(12)
        self.names, self.use = [], []
        for side in (0, 1):
            name = plain_label(name="versionName")
            button = push_button("Usar esta versão", lambda _=False, side=side: self.activate(side),
                                 "Passar a usar este texto na busca, no chat e na memória")
            cell = QHBoxLayout()
            cell.addWidget(name, 1)
            cell.addWidget(button)
            names.addLayout(cell, 1)
            self.names.append(name)
            self.use.append(button)
        layout.addLayout(names)

        self.text = QTextEdit()
        self.text.setObjectName("reading")
        self.text.setReadOnly(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                          | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.text.setAccessibleName("Os dois textos, lado a lado")
        # O texto sempre quebra na coluna; sem isto a barra pisca enquanto ele é distribuído.
        self.text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.addWidget(self.text, 1)
        self.retry = push_button("Tentar de novo", self._read)
        layout.addWidget(self.retry, alignment=Qt.AlignmentFlag.AlignHCenter)
        for keys, by in (("F3", 1), ("Shift+F3", -1)):
            QShortcut(keys, self, lambda by=by: self.step(by),
                      context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._clear()

    def restyle(self, dark):
        self._colors = ("#f4fbfc", "#5a4a12", "#ffffff") if dark else ("#142931", "#ffe58a", "#142931")
        self._current = ("#ffd54f", "#1d1a10") if dark else ("#b45309", "#ffffff")
        self.setStyleSheet(f"""
            QTextEdit {{ border: 1px solid {'#40585b' if dark else '#cfdfdc'}; border-radius: 8px;
                background: {'#16272b' if dark else '#ffffff'}; }}
            QTextEdit:focus {{ border: 2px solid {'#64e7c5' if dark else '#006a55'}; }}
            #versionName {{ font-weight: bold; }}
        """)
        if self.data:
            self._draw()

    # Leitura

    def open(self, tid, other=None):
        self.tid, self.other = tid, other
        self._read()

    def _clear(self, title=""):
        self.data, self.places, self.at = None, {}, None
        self.title.setText(title)
        for label in (self.summary, self.count, *self.names):
            label.clear()
        for button in (*self.use, self.retry):
            button.hide()
        self.text.setDocument(QTextDocument(self.text))
        self._enable()

    def _read(self):
        self._clear("Comparando…")
        tid, other = self.tid, self.other
        request = self.bridge.submit(self, lambda *_: comparison.open_comparison(tid, other), key="compare")
        request.result.connect(self._loaded)
        request.error.connect(self._failed)

    def _failed(self, exc):
        self._clear("Não foi possível comparar os textos.")
        self.summary.setText(str(exc))
        self.retry.show()

    def _loaded(self, data):
        if data is None:
            self.page.changed()
            return
        self.data = data
        result = data["comparison"]
        self.title.setText(data["title"] or "Sem título")
        self.title.setToolTip(self.title.text())
        for version, words, name, button in zip(data["versions"], result.words, self.names, self.use):
            parts = [f"{source_name(version['source_kind'])} nº {version['id']}", f"{number(words)} palavras"]
            if version["is_effective"]:
                parts.append("em uso")
            if version["has_approved_revision"]:
                parts.append("texto original, sem a revisão da IA")
            name.setText(" · ".join(parts))
            name.setToolTip(name.text())
            button.setAccessibleName(f"Usar esta versão: {source_name(version['source_kind'])}")
            button.setVisible(not version["is_effective"])
        if result.differences:
            # Arredondar para baixo: 100% só quando não há diferença.
            share = min(99.9, int(result.similarity * 1000) / 10)
            self.summary.setText(f"{share:.1f}% das palavras são iguais".replace(".", ",")
                                 + ". Maiúsculas e pontuação não contam.")
        else:
            self.summary.setText("As palavras são as mesmas nos dois textos.")
        if len({version["language_code"] for version in data["versions"]}) > 1:
            self.summary.setText("Os textos estão em idiomas diferentes: quase tudo aparece como diferença.")
        self._draw()

    def _draw(self):
        document, self.places = build(self.data["comparison"].rows, self._colors)
        document.setParent(self.text)
        document.setDefaultFont(self.text.font())
        self.text.setDocument(document)
        self._mark()
        self._enable()

    # Diferenças

    def step(self, by):
        total = len(self.places)
        if total:
            self.at = (0 if by > 0 else total - 1) if self.at is None else (self.at + by) % total
            self._mark()

    def _mark(self):
        total = len(self.places)
        if self.at is None:
            self.count.setText(f"{number(total)} diferença{'' if total == 1 else 's'}" if self.data else "")
            self.text.setExtraSelections([])
            return
        self.count.setText(f"{number(self.at + 1)} de {number(total)}")
        marks = []
        for start, end in self.places[self.at]:
            mark = QTextEdit.ExtraSelection()
            mark.cursor = QTextCursor(self.text.document())
            mark.cursor.setPosition(start)
            if not marks:
                self.text.setTextCursor(mark.cursor)
            mark.cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            mark.format.setBackground(QColor(self._current[0]))
            mark.format.setForeground(QColor(self._current[1]))
            marks.append(mark)
        self.text.setExtraSelections(marks)
        # Um terço abaixo do topo, para ver também o que vem antes.
        bar = self.text.verticalScrollBar()
        bar.setValue(bar.value() + self.text.cursorRect().top() - self.text.viewport().height() // 3)

    def _enable(self):
        for button in (self.previous, self.next):
            button.setEnabled(bool(self.places))

    # Escolha

    def activate(self, side):
        """O Leitor confere se as versões ainda são estas, avisa sobre a revisão aprovada e faz a troca."""
        tid = self.data["versions"][side]["id"]
        self.page.show_reader(False)
        self.page.reader.ask_activate(tid)
