"""Revisão por IA na tela: banco isolado, serviço real e Ollama simulado por HTTP."""

import pytest

from test_qt_library import idle, library_page, open_item, rows
from test_qt_new_transcription import box_alive, dialog, until
from test_qt_shell import qt_app, window_factory
from test_revisions_service import MODEL, SPOKEN, Ollama, add_transcription, effective, ollama

ORIGINAL = " ".join(SPOKEN)


@pytest.fixture
def review(library_page, ollama, monkeypatch):
    """Abre a revisão da primeira transcrição. `before` prepara o banco e recebe o id."""
    def create(before=None):
        monkeypatch.setattr("core.rag_bridge.on_transcription_saved", lambda tid: None)
        made = []

        def setup():
            from database import set_setting
            set_setting("ollama_url", ollama.url)
            set_setting("transcript_improvement_model", MODEL)
            made.append(add_transcription())
            if before:
                before(made[0])

        win, page = library_page(setup=setup)
        open_item(page, made[0])
        page.reader.review.click()
        settled(page.revisions)
        return win, page, page.revisions, made[0]

    return create


def settled(view):
    until(lambda: view.data and not view.busy and (view.revision is None or view.result))


def draft(tid):
    from app import revisions
    return revisions.improve(tid)


def draft_again(tid):
    from app import revisions
    return revisions.improve(tid, another=True)


def approve_all(tid):
    from app import revisions
    made = draft(tid)
    return revisions.approve(made["id"], revisions.selected_proposals(made), allow_dangerous=True)


def row(view, kind):
    return next(item for item in view.model.rows if item.data["kind"] == kind)


def pick(view, item):
    view.list.select([item.id], item.id)


def marked(text):
    return [mark.cursor.selectedText() for mark in text.extraSelections()]


# Aprimorar


def test_improve_shows_progress_and_opens_the_draft(review, ollama):
    win, page, view, tid = review()
    assert view.empty.isVisible() and not view.body.isVisible() and MODEL in view.improve.toolTip()
    ollama.gate.clear()
    view.improve.click()
    until(lambda: "trecho 1 de 1" in view.status.text())
    assert view.work.isVisible() and view.stop.hasFocus() and not view.improve.isEnabled()
    ollama.gate.set()
    until(lambda: view.revision)
    settled(view)
    assert win.focusWidget() is view.history
    assert not view.work.isVisible() and "Rascunho nº 1 pronto" in view.notice.text()
    assert view.history.currentText().startswith("nº 1 · Rascunho") and MODEL in view.facts.text()
    assert view.original.toPlainText() == ORIGINAL and view.proposed.toPlainText() != ORIGINAL
    assert effective(tid) == ORIGINAL


def test_cancel_saves_nothing_and_frees_the_button(review, ollama):
    win, page, view, tid = review()
    ollama.gate.clear()
    view.improve.click()
    until(lambda: ollama.calls)
    view.stop.click()
    until(lambda: view.running is None)
    assert view.notice.text() == "Aprimoramento cancelado. Nada foi salvo."
    assert view.improve.hasFocus() and view.improve.isEnabled() and rows("SELECT COUNT(*) FROM transcription_revisions") == [(0,)]


def test_improvement_continues_while_the_user_is_elsewhere(review, ollama):
    win, page, view, tid = review()
    ollama.gate.clear()
    view.improve.click()
    until(lambda: ollama.calls)
    view.back.click()
    assert page.deck.currentWidget() is page.reader
    ollama.gate.set()
    until(lambda: view.running is None)
    assert "Rascunho nº 1 pronto: Aula de SSH" in page.notice.text()
    page.reader.review.click()
    settled(view)
    assert view.revision["revision_number"] == 1 and view.accept.isEnabled()


def test_closing_the_window_cancels_without_a_draft(review, ollama):
    from app import library
    win, page, view, tid = review()
    ollama.gate.clear()
    view.improve.click()
    until(lambda: ollama.calls)
    win.close()
    until(lambda: not library.is_improving(tid))
    assert rows("SELECT COUNT(*) FROM transcription_revisions") == [(0,)]


def test_unavailable_ollama_is_explained_on_the_screen(review, ollama):
    from database import set_setting
    win, page, view, tid = review()
    set_setting("ollama_url", "http://127.0.0.1:9")
    view.improve.click()
    until(lambda: view.running is None)
    assert "Inicie o Ollama" in view.notice.text() and view.notice.property("level") == "error"
    assert view.improve.isEnabled()


def test_existing_draft_is_offered_before_creating_another(review, ollama):
    win, page, view, tid = review(draft)
    calls = ollama.calls
    view.improve.click()
    dialog(view, "Abrir o rascunho")
    assert ollama.calls == calls and view.running is None and view.revision["revision_number"] == 1
    view.improve.click()
    dialog(view, "Criar outro")
    until(lambda: view.running is None)
    settled(view)
    assert view.revision["revision_number"] == 2 and view.history.count() == 2


def test_draft_created_in_another_window_is_offered(review, ollama):
    win, page, view, tid = review()
    draft(tid)
    calls = ollama.calls
    view.improve.click()
    dialog(view, "Abrir o rascunho")
    until(lambda: view.revision)
    settled(view)
    assert ollama.calls == calls and view.revision["revision_number"] == 1
    draft_again(tid)
    view.improve.click()
    dialog(view, "Criar outro")
    until(lambda: view.running is None)
    settled(view)
    assert rows("SELECT COUNT(*) FROM transcription_revisions") == [(3,)]


# Histórico e comparação


def test_history_lists_every_revision_and_only_the_draft_is_editable(review):
    from app import revisions

    def before(tid):
        revisions.reject(draft(tid)["id"])
        approve_all(tid)
        draft(tid)

    win, page, view, tid = review(before)
    labels = [view.history.itemText(n) for n in range(view.history.count())]
    assert [label.rsplit(" · ", 1)[0] for label in labels] == [
        "nº 3 · Rascunho", "nº 2 · Aprovada · em uso", "nº 1 · Rejeitada"]
    assert view.revision["revision_number"] == 3 and view.accept.isVisible()
    for index in (1, 2):
        view.history.setCurrentIndex(index)
        view.history.activated.emit(index)
        settled(view)
        assert not view.accept.isVisible() and not view.refuse.isVisible() and not view.mark.isVisible()
        text = view.proposed.toPlainText()
        view.toggle([view.model.rows[0].id])
        assert view.proposed.toPlainText() == text == view.revision["improved_text"]


def test_compares_the_original_with_the_transcription_and_the_study(review):
    win, page, view, tid = review(draft)
    view.view.setCurrentIndex(1)
    assert view.proposed.toPlainText() == view.revision["study_markdown"].rstrip("\n") or \
        view.proposed.toPlainText() == view.revision["study_markdown"]
    assert view.original.toPlainText() == ORIGINAL
    view.view.setCurrentIndex(0)
    pick(view, row(view, "outtake"))
    assert marked(view.original) == ["hum deixa eu ver"] and marked(view.proposed) == []
    pick(view, view.model.rows[0])
    assert marked(view.original) == [SPOKEN[0]] and marked(view.proposed) == ["Entao vamos la pessoal."]


def test_marked_text_is_right_after_an_emoji(review):
    def before(tid):
        from test_qt_library import execute
        execute(("UPDATE transcriptions SET full_text=replace(full_text,'entao','😀 entao'), "
                 "segments_json=replace(segments_json,'entao','😀 entao') WHERE id=?", (tid,)))
        draft(tid)

    win, page, view, tid = review(before)
    pick(view, row(view, "outtake"))
    assert marked(view.original) == ["hum deixa eu ver"]


# Escolher


def test_space_and_double_click_toggle_and_rebuild_the_text(review):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, page, view, tid = review(draft)
    word = row(view, "lexical_suggestion")
    assert word.state == "Não aplicar" and "computador" not in view.proposed.toPlainText()
    pick(view, word)
    view.list.setFocus()
    QTest.keyClick(view.list, Qt.Key.Key_Space)
    assert not view.accept.isEnabled()  # espera o texto mostrado corresponder à escolha
    settled(view)
    assert "computador" in view.proposed.toPlainText() and row(view, "lexical_suggestion").state == "✓ Aplicar"
    cut = row(view, "outtake")
    view.list.scrollTo(view.model.index(view.model.find(cut.id)))
    place = view.list.visualRect(view.model.index(view.model.find(cut.id))).center()
    left = Qt.MouseButton.LeftButton
    QTest.mouseClick(view.list.viewport(), left, pos=place)
    QTest.mouseDClick(view.list.viewport(), left, pos=place)
    settled(view)
    assert "deixa eu ver" in view.proposed.toPlainText() and "removido" not in view.summary.text()
    # Várias de uma vez: primeiro todas entram, depois todas saem.
    view.list.selectAll()
    view.mark.click()
    settled(view)
    assert all(item.state == "✓ Aplicar" for item in view.model.rows) and view.mark.text() == "Não aplicar"
    view.mark.click()
    settled(view)
    assert view.proposed.toPlainText().replace("\n\n", " ") == ORIGINAL


def test_space_on_a_button_presses_the_button(review):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, page, view, tid = review(draft)
    pick(view, row(view, "lexical_suggestion"))
    view.list.setFocus()
    QTest.keyClick(view.list, Qt.Key.Key_Space)
    settled(view)
    chosen, text = view.summary.text(), view.proposed.toPlainText()
    for button, title in ((view.accept, "Comando perigoso no texto"), (view.refuse, "Rejeitar o rascunho?"),
                          (view.improve, "Já existe um rascunho")):
        button.setFocus()
        QTest.keyClick(button, Qt.Key.Key_Space)
        box = dialog(view)
        assert box.accessibleName() == title
        box.reject()
        until(lambda: not box_alive(box))
        assert (view.summary.text(), view.proposed.toPlainText()) == (chosen, text)
    view.back.setFocus()
    QTest.keyClick(view.back, Qt.Key.Key_Space)
    assert page.deck.currentWidget() is page.reader


def test_dangerous_and_unverified_are_written_not_only_coloured(review):
    win, page, view, tid = review(draft)
    risky = next(item for item in view.model.rows if item.data["dangerous"])
    assert risky.level == "error" and risky.detail.startswith("Comando perigoso")
    word = row(view, "lexical_suggestion")
    assert word.level == "held" and word.detail.startswith("Confira.")
    assert "1 comando perigoso" in view.summary.text() and "1 trecho removido" in view.summary.text()


# Decidir


def test_dangerous_approval_asks_and_the_reader_shows_the_new_text(review):
    win, page, view, tid = review(draft)
    shown = view.proposed.toPlainText()
    view.accept.click()
    dialog(view, "Cancelar")
    assert effective(tid) == ORIGINAL
    view.accept.click()
    dialog(view, "Aprovar assim mesmo")
    until(lambda: view.revision["status"] == "approved")
    settled(view)
    assert effective(tid) == shown and not view.accept.isVisible() and view.restore.isVisible()
    assert win.focusWidget() is view.history  # a janela pode não estar ativa depois da caixa
    view.back.click()
    until(lambda: page.reader.detail and page.reader.detail["active_revision"])
    idle(page)
    assert page.reader.text.toPlainText() == shown


def test_safe_approval_does_not_ask(review):
    from PySide6.QtWidgets import QMessageBox
    win, page, view, tid = review(draft)
    view.toggle([item.id for item in view.model.rows if item.data["dangerous"]])
    settled(view)
    view.accept.click()
    until(lambda: view.revision["status"] == "approved")
    assert not view.findChildren(QMessageBox) and effective(tid) != ORIGINAL


def test_reject_asks_and_keeps_the_text(review):
    win, page, view, tid = review(draft)
    view.refuse.click()
    dialog(view, "Cancelar")
    assert view.revision["status"] == "draft"
    view.refuse.click()
    dialog(view, "Rejeitar")
    until(lambda: view.revision["status"] == "rejected")
    assert effective(tid) == ORIGINAL


def test_back_to_the_original_asks_and_updates_the_reader(review):
    win, page, view, tid = review(approve_all)
    view.restore.click()
    dialog(view, "Voltar ao original")
    until(lambda: view.data and not view.revision["is_active"])
    settled(view)
    assert effective(tid) == ORIGINAL and not view.restore.isVisible()
    assert view.history.currentText().startswith("nº 1 · Aprovada · 2")
    view.back.click()
    until(lambda: page.reader.detail and not page.reader.detail["active_revision"])
    idle(page)
    assert page.reader.text.toPlainText() == ORIGINAL


def test_decision_made_elsewhere_is_shown(review):
    from app import revisions
    win, page, view, tid = review(draft)
    revisions.reject(view.revision["id"])
    view.accept.click()
    dialog(view, "Aprovar assim mesmo")
    until(lambda: view.revision["status"] == "rejected")
    assert "outra janela" in view.notice.text() and effective(tid) == ORIGINAL


def test_removed_transcription_returns_to_the_library(review):
    from test_qt_library import execute
    win, page, view, tid = review()
    execute(("DELETE FROM transcriptions WHERE id=?", (tid,)))
    view.load()
    until(lambda: page.deck.currentWidget() is page.browser)
    assert "removida" in page.notice.text()


def test_everything_fits_in_the_smallest_window(review):
    win, page, view, tid = review(approve_all_and_draft)
    win.resize(1000, 650)
    settled(view)
    for button in (view.back, view.improve, view.mark, view.restore, view.refuse, view.accept, view.view):
        area = button.rect().translated(button.mapTo(win, button.rect().topLeft()))
        assert button.isVisible() and win.rect().contains(area) and button.width() >= button.minimumSizeHint().width()


def approve_all_and_draft(tid):
    approve_all(tid)
    draft(tid)
