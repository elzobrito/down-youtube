"""Log com cor por nível. Acompanha o fim, salvo se o usuário rolou para ler."""

from datetime import datetime

from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QPlainTextEdit

MAX_LINES = 5000
_COLORS = {  # claro, escuro
    "info": ("#142931", "#f4fbfc"), "success": ("#006a55", "#64e7c5"),
    "warning": ("#805300", "#ffd479"), "error": ("#a32729", "#ffacaa"),
    "time": ("#5b7178", "#9db5b9"),
}


def level_of(line):
    """O trabalho marca o nível com um símbolo no início da linha."""
    text = line.lstrip()
    for level, marks in (("error", "❌"), ("warning", "⚠"), ("success", "✅")):
        if text.startswith(marks):
            return level
    return "info"


class JobLog(QPlainTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setAccessibleName("Log do processamento")
        self.setMaximumBlockCount(MAX_LINES)
        font = QFont("monospace")
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.setFont(font)
        self.dark = False
        self.lines = []

    def add(self, line, level=None):
        entry = (datetime.now().strftime("%H:%M:%S"), line.rstrip(), level or level_of(line))
        self.lines.append(entry)
        del self.lines[:-MAX_LINES]
        self._write([entry])

    def _write(self, entries):
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        for moment, text, level in entries:
            if not self.document().isEmpty():
                cursor.insertBlock()
            for part, color in ((f"{moment}  ", "time"), (text, level)):
                style = QTextCharFormat()
                style.setForeground(QColor(_COLORS[color][self.dark]))
                cursor.insertText(part, style)
        cursor.endEditBlock()
        if follow:
            bar.setValue(bar.maximum())

    def set_dark(self, dark):
        if dark != self.dark:
            self.dark = dark
            self.clear()
            self._write(self.lines)

    def erase(self):
        self.lines.clear()
        self.clear()

    def content(self):
        return "".join(f"[{moment}] {text}\n" for moment, text, _ in self.lines)
