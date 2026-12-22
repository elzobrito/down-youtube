"""Chat na tela: banco isolado, serviço real, memória e Ollama simulados."""

import time

import pytest

from test_chat_service import Talker, execute, indexed, prepare, saved, talker
from test_qt_library import idle, library_page, open_item
from test_qt_new_transcription import dialog, until
from test_qt_shell import qt_app, window_factory
from test_revisions_service import add_transcription, rows


@pytest.fixture
def talk(library_page, talker, monkeypatch):
    """Abre o chat da primeira transcrição. `before` prepara o banco e recebe o id."""
    def create(before=None):
        made = []

        def setup():
            prepare(talker, monkeypatch)
            made.append(indexed(add_transcription()))
            if before:
                before(made[0])

        win, page = library_page(setup=setup)
        open_item(page, made[0])
        page.reader.talk.click()
        ready(page.chat)
        return win, page, page.chat, made[0]

    return create


def ready(view):
    until(lambda: view.data and not view._reading and "Verificando" not in view.state.text()
          and view.history.count() and view.history.currentData() == view.sid)


def asked(view, text):
    view.question.setPlainText(text)
    view.send()
    assert view.running
    until(lambda: not view.running)
    ready(view)


def conversation(view):
    return view.talk.toPlainText()


def names(view):
    return [view.history.itemText(i) for i in range(view.history.count())]


def test_first_question_with_the_keyboard(talk, talker):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, page, view, tid = talk()
    assert win.focusWidget() is view.question and view.empty.isVisible() and not view.talk.isVisible()
    assert view.state.text() == "Ollama pronto · phi4-mini · Memória atualizada" and not view.go.isEnabled()
    QTest.keyClick(view.question, Qt.Key.Key_Return)
    assert not view.running
    QTest.keyClicks(view.question, "um")
    QTest.keyClick(view.question, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClicks(view.question, "dois")
    assert view.question.toPlainText() == "um\ndois" and not view.running
    talker.steps = ["Olá", "hold", " mundo"]
    QTest.keyClick(view.question, Qt.Key.Key_Enter)
    until(lambda: "Olá" in conversation(view))
    assert view.question.toPlainText() == "" and view.stop.isVisible() and not view.go.isVisible()
    assert view.state.text() == "Escrevendo…" and "um\ndois" in conversation(view) and not saved()
    view.question.setPlainText("outra")
    QTest.keyClick(view.question, Qt.Key.Key_Return)  # uma por vez; o texto fica
    assert view.question.toPlainText() == "outra" and len(talker.asked) == 1
    talker.gate.set()
    until(lambda: not view.running)
    ready(view)
    assert "Olá mundo" in conversation(view) and [row[2] for row in saved()] == ["um\ndois", "Olá mundo"]
    assert "texto completo" in view.state.text() and view.go.isVisible() and names(view)[0].startswith("um dois · ")


def test_conversations_are_listed_opened_and_deleted(talk):
    win, page, view, tid = talk()
    asked(view, "Primeira")
    view.new.click()
    ready(view)
    assert view.empty.isVisible() and names(view)[0] == "Nova conversa" and not view.remove.isEnabled()
    asked(view, "Segunda")
    assert [name.split(" · ")[0] for name in names(view)] == ["Segunda", "Primeira"]
    view.history.setCurrentIndex(1)
    view.history.activated.emit(1)
    ready(view)
    assert "Primeira" in conversation(view) and "Segunda" not in conversation(view)
    view.remove.click()
    dialog(win, "Cancelar")
    assert len(saved()) == 4
    view.remove.click()
    dialog(win, "Excluir")
    until(lambda: len(view.data["sessions"]) == 1)
    assert [row[2] for row in saved()][0] == "Segunda" and view.sid is None and view.empty.isVisible()
    view.back.click()
    assert page.deck.currentWidget() is page.reader and win.focusWidget() is page.reader.talk
    page.reader.talk.click()
    ready(view)
    assert "Segunda" in conversation(view)  # volta à última conversa


def test_answer_goes_on_while_the_person_is_elsewhere(talk, talker):
    others = []
    win, page, view, tid = talk(lambda tid: others.append(
        indexed(add_transcription(["outra"], url="https://example.org/b", title="Outra"))))
    asked(view, "Antiga")
    view.new.click()
    ready(view)
    talker.steps = ["Meio", "hold", " fim"]
    view.question.setPlainText("Demorada")
    view.send()
    until(lambda: "Meio" in conversation(view))
    view.history.setCurrentIndex(1)
    view.history.activated.emit(1)
    ready(view)
    assert "Antiga" in conversation(view) and "Meio" not in conversation(view)
    view.back.click()
    page.show_list()
    open_item(page, others[0])
    page.reader.talk.click()
    until(lambda: view.data and view.data["id"] == others[0])
    assert view.empty.isVisible() and view.stop.isVisible()
    view.back.click()
    page.show_list()
    open_item(page, tid)
    page.reader.talk.click()
    until(lambda: "Meio" in conversation(view))
    assert names(view)[0] == "Em andamento · Demorada"
    view.back.click()
    talker.gate.set()
    until(lambda: not view.running)
    assert page.notice.isVisible() and "Resposta pronta: Aula de SSH" in page.notice.text()
    assert saved()[-1][2] == "Meio fim"
    page.reader.talk.click()
    ready(view)
    assert "Meio fim" in conversation(view)


def test_failure_gives_the_question_back_and_shows_why_once(talk, talker):
    from database import set_setting
    win, page, view, tid = talk()
    set_setting("ollama_url", "http://127.0.0.1:9")
    view.question.setPlainText("Pergunta")
    view.send()
    until(lambda: not view.running)
    until(lambda: view.again.isVisible())
    assert view.question.toPlainText() == "Pergunta" and view.empty.isVisible() and not saved()
    assert "não respondeu" in view.state.text() and not view.notice.isVisible()
    assert view.state.property("level") == "error"
    set_setting("ollama_url", talker.url)
    view.again.click()
    until(lambda: "Ollama pronto" in view.state.text())
    assert not view.again.isVisible()
    talker.steps = ["Metade", "cut"]
    view.send()
    until(lambda: not view.running)
    ready(view)
    assert view.notice.isVisible() and "antes do fim" in view.notice.text()
    assert "Metade" in conversation(view) and "[Resposta interrompida]" in conversation(view)


def test_stop_keeps_what_was_written(talk, talker):
    win, page, view, tid = talk()
    talker.steps = ["Metade", "hold", "nunca"]
    view.question.setPlainText("a")
    view.send()
    until(lambda: "Metade" in conversation(view))
    view.stop.setFocus()
    view.stop.click()
    until(lambda: not view.running)
    assert talker.dropped.wait(5) and win.focusWidget() is view.question and not view.notice.isVisible()
    assert saved()[1][2].startswith("Metade")
    talker.steps = ["hold"]
    view.question.setPlainText("b")
    view.send()
    until(lambda: view.state.text() == "Lendo o material…")
    view.stop.click()
    until(lambda: not view.running)
    assert view.question.toPlainText() == "b" and len(saved()) == 2


def test_closing_during_the_answer_is_quick_and_keeps_the_text(talk, talker):
    win, page, view, tid = talk()
    talker.steps = ["Metade", "hold", "nunca"]
    view.question.setPlainText("a")
    view.send()
    until(lambda: "Metade" in conversation(view))
    started = time.monotonic()
    win.close()
    until(lambda: win._finished)
    assert time.monotonic() - started < 3 and saved()[1][2].startswith("Metade")


def test_long_answer_does_not_block_and_respects_the_scroll(talk, talker):
    from PySide6.QtCore import QTimer
    win, page, view, tid = talk()
    talker.steps = [f"Linha {n} da resposta.\n\n" for n in range(1500)] + ["hold", "Última."]
    gaps, last = [], [time.perf_counter()]

    def beat():
        now = time.perf_counter()
        gaps.append(now - last[0])
        last[0] = now

    timer = QTimer(view)
    timer.timeout.connect(beat)
    timer.start(5)
    view.question.setPlainText("a")
    view.send()
    until(lambda: "Linha 1499" in conversation(view), 20)
    timer.stop()
    assert max(gaps) < 1
    bar = view.talk.verticalScrollBar()
    assert bar.value() >= bar.maximum() - 4
    bar.setValue(100)
    talker.gate.set()
    until(lambda: not view.running)
    ready(view)
    assert "Última." in conversation(view) and bar.value() == 100


def test_model_text_is_formatted_but_never_html_nor_loads_files(talk, talker, tmp_path):
    from PySide6.QtGui import QPixmap
    image = tmp_path / "local.png"
    QPixmap(400, 300).save(str(image))
    talker.steps = [f"**Forte** e <b>cru</b> ![foto]({image.as_uri()})\n\n- um\n- dois\n\nuse ~/a e ~/b"]
    win, page, view, tid = talk()
    asked(view, "<i>oi</i> **literal**")
    text = conversation(view)
    assert "<i>oi</i> **literal**" in text and "<b>cru</b>" in text and "**Forte**" not in text and "Forte" in text
    assert "~/a e ~/b" in text and view.talk.document().size().height() < 300
    lists = {block.textList() for block in blocks(view) if block.textList()}
    assert lists
    assert not any(block.text() == "" and block.blockFormat().lineHeightType() == 0 for block in list(blocks(view))[1:-1])


def blocks(view):
    block = view.talk.document().begin()
    while block.isValid():
        yield block
        block = block.next()


def test_each_conversation_shows_its_version_and_scope_default(library_page, talker, monkeypatch):
    from app import chat, library
    group = {}

    def setup():
        from database import add_video, set_setting
        prepare(talker, monkeypatch)
        set_setting("rag_default_scope", "library")
        group.update(library.create_comparison_group(add_video("https://example.org/g", title="Dois"),
                                                     active_text="ativo", alternative_text="outro"))
        chat.answer(group["active_id"], "a")

    win, page = library_page(setup=setup)
    open_item(page, group["active_id"])
    page.reader.talk.click()
    view = page.chat
    ready(view)
    assert f"nº {group['active_id']}" in names(view)[0] and view.scope.currentData() is True


def test_deleted_elsewhere_goes_back_to_the_library(talk):
    from app import library
    win, page, view, tid = talk()
    view.back.click()
    library.delete_version(tid)
    page.show_chat(tid)
    until(lambda: page.deck.currentWidget() is page.browser)
    idle(page)
    assert "removida" in page.notice.text()


def test_everything_fits_the_smallest_window_in_both_themes(talk):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QComboBox, QPushButton
    win, page, view, tid = talk()
    asked(view, "a")
    win.resize(1000, 650)
    for name in ("Dark (Custom)", "Light (Custom)"):
        win.apply_theme(name)
        QTest.qWait(50)
        assert "Olá, tudo bem." in conversation(view) and view.talk.height() > 200
        for widget in view.findChildren(QPushButton) + view.findChildren(QComboBox):
            if widget.isVisible():
                assert view.rect().contains(widget.geometry()) and widget.accessibleName()
                assert isinstance(widget, QComboBox) or widget.width() >= widget.sizeHint().width()


def pick(view, row):
    view.history.setCurrentIndex(row)
    view.history.activated.emit(row)


def test_late_reading_never_lands_in_another_conversation(talk, talker, monkeypatch):
    from threading import Event
    from app import chat
    win, page, view, tid = talk()
    asked(view, "Antiga")
    view.new.click()
    ready(view)
    talker.steps = ["PARCIAL", "hold", " FINAL"]
    view.question.setPlainText("Nova")
    view.send()
    until(lambda: "PARCIAL" in conversation(view))
    gate, started, read = Event(), Event(), chat.messages

    def slow(sid):
        started.set()
        gate.wait(5)
        return read(sid)

    monkeypatch.setattr(chat, "messages", slow)
    pick(view, 1)
    until(started.is_set)
    pick(view, 0)  # volta antes de a leitura da antiga terminar
    gate.set()
    until(lambda: not any(slot[1] == "messages" for slot, _ in view.bridge._pending.values()))
    assert "PARCIAL" in conversation(view) and "Antiga" not in conversation(view)
    talker.gate.set()
    until(lambda: not view.running)
    ready(view)
    assert "PARCIAL FINAL" in conversation(view) and "Antiga" not in conversation(view)


def test_question_that_failed_elsewhere_comes_back(talk, talker):
    win, page, view, tid = talk()
    talker.steps = ["Olá"]
    asked(view, "Antiga")
    view.new.click()
    ready(view)
    talker.steps = ["hold", "cut"]
    view.question.setPlainText("Perdida?")
    view.send()
    until(lambda: view.state.text() == "Lendo o material…")
    pick(view, 1)
    ready(view)
    talker.gate.set()
    until(lambda: not view.running)
    ready(view)
    assert "“Perdida?” não foi respondida" in view.notice.text() and view.notice.property("level") == "error"
    assert view.question.toPlainText() == "" and not view.recover.isVisible() and len(saved()) == 2
    view.new.click()
    ready(view)
    assert view.question.toPlainText() == "Perdida?" and view.notice.isVisible() and not view.lost
    # O mesmo ao sair do chat: a tela volta à conversa da pergunta.
    talker.gate.clear()
    view.send()
    until(lambda: view.state.text() == "Lendo o material…")
    view.back.click()
    talker.gate.set()
    until(lambda: not view.running)
    assert "não foi respondida" in page.notice.text()
    page.reader.talk.click()
    ready(view)
    assert view.sid is None and view.question.toPlainText() == "Perdida?" and len(saved()) == 2


def test_failed_question_does_not_replace_what_is_being_typed(talk, talker):
    win, page, view, tid = talk()
    talker.steps = ["hold", "cut"]
    view.question.setPlainText("Primeira")
    view.send()
    until(lambda: view.state.text() == "Lendo o material…")
    view.question.setPlainText("Digitando")
    talker.gate.set()
    until(lambda: not view.running)
    ready(view)
    assert view.question.toPlainText() == "Digitando" and view.recover.isVisible() and view.notice.isVisible()
    view.recover.click()
    assert view.question.toPlainText() == "Primeira" and win.focusWidget() is view.question
    talker.steps = ["Certo"]
    view.send()
    until(lambda: not view.running)
    ready(view)
    assert [row[2] for row in saved()] == ["Primeira", "Certo"]
    view.new.click()
    ready(view)
    assert view.question.toPlainText() == "Digitando" and not view.lost  # o que estava no campo também volta


def test_answer_cut_elsewhere_is_reported_as_a_failure(talk, talker):
    win, page, view, tid = talk()
    talker.steps = ["Olá"]
    asked(view, "Antiga")
    view.new.click()
    ready(view)
    talker.steps = ["Metade", "hold", "cut"]
    view.question.setPlainText("Cortada")
    view.send()
    until(lambda: "Metade" in conversation(view))
    pick(view, 1)
    ready(view)
    talker.gate.set()
    until(lambda: not view.running)
    ready(view)
    assert "“Cortada” foi interrompida" in view.notice.text() and view.notice.property("level") == "error"
    assert "Resposta pronta" not in page.notice.text() and "Metade" not in conversation(view)
    until(lambda: "Ollama pronto" in view.state.text())  # e não a base da resposta da outra
    pick(view, next(i for i, name in enumerate(names(view)) if name.startswith("Cortada")))
    ready(view)
    assert "Metade" in conversation(view) and "[Resposta interrompida]" in conversation(view)
