"""Campo de entrada: um link ou arquivo por linha."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QPlainTextEdit

MAX_VISIBLE = 5


def from_mime(data):
    """Linhas de um conteúdo colado ou arrastado. Arquivos viram o caminho local."""
    if data.hasUrls():
        return [url.toLocalFile() if url.isLocalFile() else url.toString() for url in data.urls()]
    return [line.strip() for line in data.text().splitlines() if line.strip()]


class LinkField(QPlainTextEdit):
    submitted = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("links")
        self.setPlaceholderText("Cole links ou arraste arquivos")
        self.setAccessibleName("Links ou arquivos para transcrever")
        self.setToolTip("Um link ou arquivo por linha. Enter transcreve, Shift+Enter abre outra linha, Esc limpa.")
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setTabChangesFocus(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(4)
        self.document().blockCountChanged.connect(self._fit)
        self._fit()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.FontChange:
            self._fit()

    def _fit(self, *_):
        lines = min(MAX_VISIBLE, max(1, self.blockCount()))
        self.setFixedHeight(round(lines * self.fontMetrics().lineSpacing()) + 28)

    def lines(self):
        return [line.strip() for line in self.toPlainText().splitlines() if line.strip()]

    def set_lines(self, lines):
        self.setPlainText("\n".join(lines))
        self.moveCursor(self.textCursor().MoveOperation.End)

    def add_lines(self, lines):
        self.set_lines([*self.lines(), *lines])

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
        elif (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.submitted.emit()
        else:
            super().keyPressEvent(event)

    def canInsertFromMimeData(self, data):
        return data.hasUrls() or data.hasText()

    def insertFromMimeData(self, data):
        lines = from_mime(data)
        if data.hasUrls() or len(lines) > 1:
            # Cada entrada em sua linha, mesmo com o cursor no meio de outra.
            self.add_lines(lines)
        elif lines:
            self.insertPlainText(lines[0])
