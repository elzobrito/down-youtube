"""Log: cor por nível, rolagem, gravação em arquivo e limpeza confirmada."""

from test_qt_new_transcription import dialog, page  # noqa: F401
from test_qt_shell import qt_app, until, window_factory  # noqa: F401


def color_at(log, block):
    from PySide6.QtGui import QTextCursor
    cursor = QTextCursor(log.document().findBlockByNumber(block))
    cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
    return cursor.charFormat().foreground().color().name()


def test_levels_have_colors_in_both_themes(qt_app):
    from gui_qt.widgets.job_log import _COLORS, JobLog
    log = JobLog()
    for line in ("texto", "✅ feito", "⚠️ cuidado", "❌ erro"):
        log.add(line)
    levels = ("info", "success", "warning", "error")
    assert [color_at(log, i) for i in range(4)] == [_COLORS[level][0] for level in levels]
    log.set_dark(True)
    assert [color_at(log, i) for i in range(4)] == [_COLORS[level][1] for level in levels]
    assert log.content().count("\n") == 4 and "] ✅ feito\n" in log.content()


def test_follows_the_end_unless_the_user_is_reading(qt_app):
    from gui_qt.widgets.job_log import JobLog
    log = JobLog()
    log.resize(300, 120)
    log.show()
    for i in range(60):
        log.add(f"linha {i}")
    bar = log.verticalScrollBar()
    assert bar.value() == bar.maximum() > 0
    bar.setValue(3)
    log.add("nova")
    assert bar.value() == 3
    log.close()


def test_save_and_clear(page, tmp_path):  # noqa: F811
    from PySide6.QtWidgets import QFileDialog
    page.card.log.add("❌ ação com acento")
    page.save_log()
    box = page.findChild(QFileDialog)
    target = tmp_path / "saida.txt"
    box.fileSelected.emit(str(target))
    until(target.exists)
    until(lambda: "Log salvo" in page.notice.text())
    assert "❌ ação com acento" in target.read_text(encoding="utf-8")
    box.close()
    page.ask_erase()
    dialog(page, "Cancelar")
    assert page.card.log.lines
    page.ask_erase()
    dialog(page, "Limpar")
    assert not page.card.log.lines and not page.card.log.toPlainText()
