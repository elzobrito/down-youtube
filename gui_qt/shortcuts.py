"""Atalhos globais e menu de edição comum às telas atuais e futuras."""

from PySide6.QtCore import QObject, QEvent, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QComboBox, QLineEdit, QMenu, QPlainTextEdit, QTextEdit, QWidget,
)


def _editor(widget):
    if isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit)):
        return widget
    if isinstance(widget, QComboBox):
        return widget.lineEdit()
    return None


def edit_menu(field):
    menu = QMenu(field)
    menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    menu.setAccessibleName("Edição")
    writable = not field.isReadOnly()
    if isinstance(field, QLineEdit):
        selection = field.hasSelectedText() and field.echoMode() == QLineEdit.EchoMode.Normal
        content = bool(field.text())
        paste = bool(QApplication.clipboard().text())
        undo, redo = field.isUndoAvailable(), field.isRedoAvailable()
    else:
        selection = field.textCursor().hasSelection()
        content = not field.document().isEmpty()
        paste = field.canPaste()
        undo, redo = field.document().isUndoAvailable(), field.document().isRedoAvailable()
    for label, callback, enabled in (
        ("Desfazer", field.undo, writable and undo),
        ("Refazer", field.redo, writable and redo),
        ("Recortar", field.cut, writable and selection),
        ("Copiar", field.copy, selection),
        ("Colar", field.paste, writable and paste),
        ("Selecionar tudo", field.selectAll, content),
        ("Limpar", field.clear, writable and content),
    ):
        action = menu.addAction(label)
        action.setEnabled(enabled)
        action.triggered.connect(callback)
    return menu


class Shortcuts(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        QShortcut(QKeySequence("Ctrl+L"), window, window.focus_link)
        # Ctrl+A permanece nativo, inclusive para campos criados posteriormente.
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, target, event):
        kind = event.type()
        if kind not in (QEvent.Type.ContextMenu, QEvent.Type.KeyPress):
            return False
        if not isinstance(target, QWidget) or target.window() != self.window:
            return False
        if kind == QEvent.Type.KeyPress:
            if (event.key() == Qt.Key.Key_Escape and not event.modifiers()
                    and _editor(QApplication.focusWidget()) is None):
                self.window.cancel_active()
                return True
            return False
        field = _editor(target) or _editor(target.parentWidget())
        if field is None:
            return False
        pos = event.globalPos()
        if event.reason() == event.Reason.Keyboard:
            pos = field.mapToGlobal(field.rect().center())
        edit_menu(field).popup(pos)
        return True
