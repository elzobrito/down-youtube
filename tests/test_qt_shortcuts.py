from dataclasses import replace

import pytest

from test_qt_shell import qt_app, until, window_factory


def test_link_select_all_and_escape(window_factory, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit
    from gui_qt import navigation, window

    class Link(QLineEdit):
        def focus_link(self):
            self.setFocus()

    factories = {"new_transcription": lambda w: Link("link"), "history": lambda w: None}
    pages = [replace(p, factory=factories.get(p.name, p.factory)) for p in navigation.PAGES]
    win = window_factory(pages)
    win.navigate("history")
    win.buttons["history"].setFocus()
    QTest.keyClick(win, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    field = win.views["new_transcription"]
    assert field.hasFocus()
    QTest.keyClick(field, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert field.selectedText() == "link"
    calls = []
    monkeypatch.setattr(window.jobs, "cancel_job", calls.append)
    win.active_job_id = "x"
    QTest.keyClick(field, Qt.Key.Key_Escape)
    assert not win.bridge._pending
    win.toggle.setFocus()
    QTest.keyClick(win.toggle, Qt.Key.Key_Escape)
    until(lambda: not win.bridge._pending)
    assert calls == ["x"]


@pytest.mark.parametrize("kind", ["QLineEdit", "QTextEdit", "QPlainTextEdit"])
def test_edit_menu_keyboard_and_read_only(window_factory, kind):
    from PySide6 import QtWidgets
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtGui import QContextMenuEvent
    from PySide6.QtTest import QTest
    from gui_qt.shortcuts import edit_menu
    win = window_factory()
    field = getattr(QtWidgets, kind)("abc", win)
    field.show()
    field.setFocus()
    assert field.hasFocus()
    QTest.keyClick(field, Qt.Key.Key_Escape)
    assert not win.bridge._pending
    QTest.keyClick(field, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    target = field.viewport() if hasattr(field, "viewport") else field
    event = QContextMenuEvent(QContextMenuEvent.Reason.Keyboard, QPoint(), QPoint())
    QtWidgets.QApplication.sendEvent(target, event)
    menu = field.findChild(QtWidgets.QMenu)
    assert menu.isVisible()
    actions = {a.text(): a for a in menu.actions()}
    assert {"Copiar", "Recortar", "Colar", "Selecionar tudo", "Limpar"} <= actions.keys()
    assert actions["Copiar"].isEnabled()
    actions["Limpar"].trigger()
    menu.close()
    assert (field.text() if kind == "QLineEdit" else field.toPlainText()) == ""
    if kind == "QLineEdit":
        field.insert("x")
    else:
        field.setPlainText("x")
    field.setReadOnly(True)
    readonly = {a.text(): a for a in edit_menu(field).actions()}
    assert not any(readonly[name].isEnabled() for name in ("Limpar", "Recortar", "Colar"))


def test_escape_resumed_job_does_not_cancel_another_process(window_factory, monkeypatch):
    import os
    from types import SimpleNamespace
    from gui_qt import window
    win = window_factory()
    calls = []
    job = SimpleNamespace(id="local", executor_pid=-1)
    monkeypatch.setattr(window.jobs, "list_jobs", lambda **kwargs: [job])
    monkeypatch.setattr(window.jobs, "cancel_job", calls.append)
    win.cancel_active()
    until(lambda: not win.bridge._pending)
    assert not calls
    job.executor_pid = os.getpid()
    win.cancel_active()
    until(lambda: not win.bridge._pending)
    assert calls == ["local"]
