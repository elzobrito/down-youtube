"""Tela da Biblioteca: serviço real em banco isolado e falhas simuladas."""

import sqlite3
import threading
import time

import pytest

from test_qt_shell import qt_app, until, window_factory


@pytest.fixture
def library_page(window_factory, monkeypatch, tmp_path):
    from config import Config
    from database import init_database
    from gui_qt.pages import library as page_module

    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)

    def create(count=0, setup=None, wait=True, **options):
        win = window_factory()
        Config._instance = None
        init_database()
        if count:
            seed(count)
        if setup:
            setup()
        from gui_qt.navigation import Page
        win.pages["library"] = Page("library", "Biblioteca", "library",
                                    lambda w: page_module.LibraryPage(w, **options))
        page = win.navigate("library")
        if wait:
            idle(page)
        return win, page

    yield create
    Config._instance = None


def connect():
    from config import Config
    return sqlite3.connect(str(Config().db_path), timeout=10)


def execute(*commands):
    db = connect()
    try:
        with db:
            for sql, params in commands:
                db.execute(sql, params)
    finally:
        db.close()


def rows(sql, *params):
    db = connect()
    try:
        return db.execute(sql, params).fetchall()
    finally:
        db.close()


def insert(tid, *, title=None, channel="Canal", language="portuguese", text="texto", date=None, used=0):
    date = date or f"2026-01-01 {tid // 3600:02}:{tid // 60 % 60:02}:{tid % 60:02}"
    return (
        ("INSERT INTO videos(id,url,title,channel) VALUES(?,?,?,?)",
         (tid, f"https://example.org/{tid}", title, channel)),
        ("INSERT INTO transcriptions(id,video_id,language,full_text,word_count,duration_seconds,created_at,is_used) "
         "VALUES(?,?,?,?,?,?,?,?)", (tid, tid, language, text, len(text.split()), 61, date, used)),
    )


def seed(count, **values):
    commands = []
    for tid in range(1, count + 1):
        commands.extend(insert(tid, **{"title": f"Aula {tid:05}", **values}))
    execute(*commands)


def ids(page):
    return [item["id"] for item in page.model.items]


def idle(page):
    until(lambda: not page._loading and not page._debounce.isActive()
          and not page.reader.reading and not page.reader.busy, 20)


def search(page, value):
    page.search.setText(value)
    idle(page)


def open_item(page, tid):
    page.open_index(page.model.index(page.model.row(tid)))
    until(lambda: page.reader.detail and page.reader.detail["id"] == tid)


def dialog(page):
    from PySide6.QtWidgets import QMessageBox
    found = []

    def visible():
        found[:] = [box for box in page.findChildren(QMessageBox) if box.isVisible()]
        return found

    until(visible)
    return found[0]


def press(page, text):
    box = dialog(page)
    next(b for b in box.buttons() if b.text().startswith(text)).click()


def scroll_to_end(page):
    """Rola como o usuário, até não haver mais páginas."""
    bar = page.view.verticalScrollBar()
    while page.model.rowCount() < page.model.total:
        count = page.model.rowCount()
        bar.setValue(bar.maximum())
        until(lambda: page.model.rowCount() > count)
        idle(page)


# Lista, busca e filtros


def test_all_150_portuguese_items_reachable_and_filtered(library_page):
    win, page = library_page(150)
    assert page.model.total == 150 and page.model.rowCount() == 50
    assert page.stats.text().startswith("150 transcrições")
    scroll_to_end(page)
    assert ids(page) == list(range(150, 0, -1))
    page.language.setCurrentIndex(page.language.findData("pt"))
    idle(page)
    assert page.model.total == 150 and page.stats.text().startswith("150 resultados")
    page.language.setCurrentIndex(page.language.findData("en"))
    idle(page)
    assert page.model.total == 0 and "Nada encontrado" in page.message.text()
    assert page.message.isVisible() and not page.view.isVisible()


def test_item_fields_and_missing_values(library_page):
    from gui_qt.models.library import describe

    def setup():
        execute(*insert(1, title="Aula", channel="Canal", text="um dois", date="2026-12-18 10:00:00", used=1),
                *insert(2, language=None, channel=None, date="2026-12-19 12:00:00"),
                ("UPDATE transcriptions SET duration_seconds=NULL, word_count=NULL, source_kind='caption_auto' WHERE id=2", ()))

    win, page = library_page(setup=setup)
    assert describe(page.model.item(1)) == (
        "Aula", "Canal", "2 palavras", "18/12/2026", "01:01", "PT", "Usada", "Whisper")
    assert describe(page.model.item(2)) == (
        "Sem título", "Sem canal", "0 palavras", "19/12/2026", "—", "—", "Não usada", "Legenda automática")
    for cards in (True, False):
        page.set_mode(cards)
        assert not page.grab().isNull()


def test_dates_are_shown_in_local_time(monkeypatch):
    pytest.importorskip("PySide6")
    from gui_qt.models.library import local_date
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "UTC+3")
        time.tzset()
        assert local_date("2026-12-19 00:55:00") == "18/12/2026"
        assert local_date("2026-12-19 03:00:00") == "19/12/2026"
        assert local_date("2026-12-19T00:55:00+00:00") == "18/12/2026"
        assert local_date(None) == "" and local_date("inválida") == "inválida"
    time.tzset()


def test_search_fields_wildcards_and_clear(library_page):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    def setup():
        execute(*insert(1, title="Título único", text="algo"),
                *insert(2, title="B", channel="Órbita"),
                *insert(3, title="C", text="palavra escondida no conteúdo"),
                *insert(4, title="D"), *insert(5, title="100% certo"), *insert(6, title="nome_composto"),
                ("UPDATE videos SET audio_path='/tmp/gravação.wav' WHERE id=4", ()))

    win, page = library_page(setup=setup)
    for term, expected in (("único", [1]), ("Órbita", [2]), ("escondida", [3]),
                           ("gravação", [4]), ("%", [5]), ("_", [6])):
        search(page, term)
        assert ids(page) == expected, term
    page.clear.click()
    idle(page)
    assert page.model.total == 6 and not page.clear.isEnabled()
    search(page, "único")
    page.search.setFocus()
    QTest.keyClick(page.search, Qt.Key.Key_Escape)
    idle(page)
    assert page.search.text() == "" and page.model.total == 6


def test_typing_waits_and_sends_one_query(library_page, monkeypatch):
    from PySide6.QtTest import QTest
    from app import library
    win, page = library_page(5)
    real, queries = library.query_transcriptions, []

    def record(**kw):
        queries.append((kw["query"], time.monotonic()))
        return real(**kw)

    monkeypatch.setattr(library, "query_transcriptions", record)
    for char in "Aula 00003":
        QTest.keyClicks(page.search, char)
        last = time.monotonic()
    idle(page)
    assert [q[0] for q in queries] == ["Aula 00003"] and queries[0][1] - last >= .24
    assert ids(page) == [3]


def test_late_answer_never_replaces_current_search(library_page, monkeypatch):
    from app import library
    win, page = library_page(5)
    real, entered, release = library.query_transcriptions, threading.Event(), threading.Event()

    def slow(**kw):
        result = real(**kw)
        if kw["query"] == "Aula 00001":
            entered.set()
            release.wait(5)
        return result

    monkeypatch.setattr(library, "query_transcriptions", slow)
    page.search.setText("Aula 00001")
    page.refresh()
    assert entered.wait(3)
    search(page, "Aula 00002")
    assert ids(page) == [2]
    release.set()
    until(lambda: not win.bridge._pending)
    assert ids(page) == [2] and page.model.total == 1


def test_escape_in_search_keeps_active_job(library_page, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from gui_qt import window
    win, page = library_page(2)
    cancelled = []
    monkeypatch.setattr(window.jobs, "cancel_job", lambda job: cancelled.append(job) or True)
    win.active_job_id = "trabalho"
    page.search.setFocus()
    page.search.setText("x")
    for _ in range(2):  # Com texto e já vazio.
        QTest.keyClick(page.search, Qt.Key.Key_Escape)
    idle(page)
    until(lambda: not win.bridge._pending)
    assert page.search.text() == "" and cancelled == []


def test_empty_error_and_retry(library_page, monkeypatch):
    from app import library
    win, page = library_page()
    assert "Sem transcrições" in page.message.text() and not page.retry.isVisible()
    real = library.query_transcriptions

    def broken(**kw):
        raise sqlite3.OperationalError("<b>database is locked</b>")

    monkeypatch.setattr(library, "query_transcriptions", broken)
    page.reload.click()
    idle(page)
    assert page.retry.isVisible() and "<b>database is locked</b>" in page.message.text()
    monkeypatch.setattr(library, "query_transcriptions", real)
    execute(*insert(1, title="Nova"))
    page.retry.click()
    idle(page)
    assert ids(page) == [1] and not page.retry.isVisible()


def test_error_on_next_page_keeps_loaded_items(library_page, monkeypatch):
    from app import library
    win, page = library_page(120)
    real = library.query_transcriptions
    monkeypatch.setattr(library, "query_transcriptions", lambda **kw: 1 / 0)
    bar = page.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    idle(page)
    assert page.model.rowCount() == 50 and page.view.isVisible() and page.retry.isVisible()
    assert "Não foi possível" in page.notice.text()
    monkeypatch.setattr(library, "query_transcriptions", real)
    page.retry.click()
    idle(page)
    scroll_to_end(page)
    assert ids(page) == list(range(120, 0, -1)) and not page.retry.isVisible()


# Mudanças com a lista aberta


def test_used_and_preview_do_not_rebuild_list(library_page, monkeypatch):
    """Marcar ou abrir não pode fazer a próxima página refazer a lista."""
    def setup():
        seed(150)
        execute(("UPDATE videos SET title=NULL, channel=NULL WHERE id=101", ()))

    win, page = library_page(setup=setup)
    resets = []
    page.model.modelReset.connect(lambda: resets.append(True))
    page.view.scrollTo(page.model.index(page.model.row(101)))
    idle(page)
    open_item(page, 101)
    position = page.view.verticalScrollBar().value()
    page.reader.used.click()
    idle(page)
    assert page.model.item(101)["is_used"] is True and page.model.item(101)["title"] is None
    assert page.notice.isVisible() and page.notice.text() == "Marcada como usada."
    page.reader.back.click()
    assert page.view.verticalScrollBar().value() == position
    assert page.view.currentIndex().row() == page.model.row(101) and page.view.hasFocus()
    scroll_to_end(page)
    assert ids(page) == list(range(150, 0, -1)) and resets == []


@pytest.mark.parametrize("change", ["insert", "delete", "both"])
def test_change_between_pages_neither_repeats_nor_skips(library_page, change):
    win, page = library_page(160)
    selected = 140
    page.view.setCurrentIndex(page.model.index(page.model.row(selected)))
    commands = []
    expected = set(range(1, 161))
    if change in ("insert", "both"):
        commands.extend(insert(161, title="Nova"))
        expected.add(161)
    if change in ("delete", "both"):
        commands.append(("DELETE FROM transcriptions WHERE id=150", ()))
        expected.remove(150)
    execute(*commands)
    scroll_to_end(page)
    assert len(ids(page)) == len(set(ids(page))) == page.model.total
    if change != "both":  # O mesmo total e a mesma fronteira não revelam a troca anterior.
        assert set(ids(page)) == expected
    assert page.view.currentIndex().data(256)["id"] == selected
    page.reload.click()
    idle(page)
    assert ids(page) == sorted(expected, reverse=True)


def test_change_during_read_recovers(library_page, monkeypatch):
    """O total lido antes dos itens pode ficar velho; a leitura se repete sozinha."""
    from app import library
    win, page = library_page(60)
    real, calls = library.query_transcriptions, []

    def stale(**kw):
        calls.append(kw)
        result = real(**kw)
        if len(calls) < 3:
            result = {**result, "total": result["total"] - 1, "items": result["items"][:-2]}
        return result

    monkeypatch.setattr(library, "query_transcriptions", stale)
    page.refresh()
    idle(page)
    assert page.model.total == 60 and ids(page) == list(range(60, 10, -1))
    # Uma biblioteca que nunca se estabiliza termina em erro, sem repetir para sempre.
    calls.clear()
    monkeypatch.setattr(library, "query_transcriptions",
                        lambda **kw: calls.append(kw) or {"items": [], "total": 9})
    page.refresh()
    idle(page)
    assert len(calls) == 3 and page.retry.isVisible()


def test_stale_item_is_refused_not_applied_to_neighbour(library_page):
    win, page = library_page(6)
    open_item(page, 3)
    execute(("DELETE FROM transcriptions WHERE id=3", ()))
    page.reader.used.click()
    idle(page)
    assert "mudou ou foi removida" in page.notice.text()
    assert ids(page) == [6, 5, 4, 2, 1] and page.deck.currentWidget() is page.browser
    assert rows("SELECT COUNT(*) FROM transcriptions WHERE is_used=1") == [(0,)]
    # Abrir pela lista um item já removido também é recusado.
    execute(("DELETE FROM transcriptions WHERE id=4", ()))
    page.open_index(page.model.index(page.model.row(4)))
    idle(page)
    assert ids(page) == [6, 5, 2, 1] and page.reader.detail is None


def test_end_key_loads_everything_once_and_can_be_cancelled(library_page, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app import library
    win, page = library_page(400)
    real, calls = library.query_transcriptions, []
    monkeypatch.setattr(library, "query_transcriptions", lambda **kw: calls.append(kw) or real(**kw))
    page.view.setFocus()
    QTest.keyClick(page.view, Qt.Key.Key_End)
    idle(page)
    assert len(calls) == 1 and page.model.rowCount() == 400
    assert page.view.currentIndex().data(256)["id"] == 1
    page.refresh()
    idle(page)
    entered, release = threading.Event(), threading.Event()

    def slow(**kw):
        if kw["limit"] > 100:
            entered.set()
            release.wait(5)
        return real(**kw)

    monkeypatch.setattr(library, "query_transcriptions", slow)
    QTest.keyClick(page.view, Qt.Key.Key_End)
    assert entered.wait(3)
    search(page, "Aula 00007")
    release.set()
    until(lambda: not win.bridge._pending)
    assert ids(page) == [7]


def test_leaving_and_returning_keeps_place(library_page, monkeypatch):
    from app import library
    win, page = library_page(150)
    scroll_to_end(page)
    page.view.scrollTo(page.model.index(90))
    position = page.view.verticalScrollBar().value()
    assert position
    execute(*insert(200, title="Chegou", date="2025-01-01"))
    win.navigate("queue")
    win.navigate("library")
    idle(page)
    assert page.model.total == 151 and page.model.rowCount() == 150
    assert page.view.verticalScrollBar().value() == position
    # Sair durante a prévia ou durante uma ação não prende nenhum botão.
    real, release = library.get_transcription_detail, threading.Event()
    monkeypatch.setattr(library, "get_transcription_detail", lambda tid: release.wait(5) and real(tid))
    page.open_index(page.model.index(90))
    win.navigate("queue")
    win.navigate("library")
    release.set()
    idle(page)
    assert page.reader.detail["id"] == ids(page)[90]
    assert all(b.isEnabled() for b in (page.reader.back, page.reader.copy, page.reader.used, page.reader.delete, page.reader.mode))
    release.clear()
    page.reader.delete.click()
    win.navigate("queue")
    release.set()
    idle(page)
    from PySide6.QtWidgets import QMessageBox
    assert not [b for b in page.findChildren(QMessageBox) if b.isVisible()]
    win.navigate("library")
    idle(page)
    assert page.reader.delete.isEnabled() and page.reader.back.isEnabled()


def test_restoring_window_keeps_preview(library_page):
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtGui import QShowEvent
    win, page = library_page(3)
    open_item(page, 2)

    class Restored(QShowEvent):
        def spontaneous(self):
            return True

    page.showEvent(Restored())
    QCoreApplication.processEvents()
    assert page.reader.detail["id"] == 2 and not page._loading


def test_closing_window_during_load_and_debounce(library_page, monkeypatch, capfd):
    from app import library
    win, page = library_page(5)
    entered, release = threading.Event(), threading.Event()
    real = library.query_transcriptions

    def slow(**kw):
        entered.set()
        release.wait(5)
        return real(**kw)

    monkeypatch.setattr(library, "query_transcriptions", slow)
    page.refresh()
    assert entered.wait(3)
    win.close()
    until(lambda: win._exiting)
    page.search.setText("tarde")
    release.set()
    until(lambda: win._finished)
    until(lambda: not page._debounce.isActive())
    assert "Traceback" not in capfd.readouterr().err


# Prévia


def revise(tid, improved="texto aprimorado agora", study="# Estudo <b>x</b>"):
    from database import approve_transcription_revision, create_transcription_revision
    revision = create_transcription_revision(
        tid, model="modelo-x", prompt_version="1", glossary_version="1",
        improved_text=improved, study_markdown=study)
    approve_transcription_revision(revision["id"])


def test_preview_versions_words_and_copy(library_page, qt_app):
    def setup():
        seed(2)
        revise(2)

    win, page = library_page(setup=setup)
    open_item(page, 1)
    model = page.reader.mode.model()
    assert page.reader.title.text() == "Aula 00001" and page.reader.channel.text() == "Canal"
    assert page.reader.url == "https://example.org/1" and "Sem revisão ativa" in page.reader.revision.text()
    assert [model.item(i).isEnabled() for i in range(3)] == [True, False, False]
    page.reader.copy.click()
    assert qt_app.clipboard().text() == "texto"
    page.reader.back.click()
    open_item(page, 2)
    assert [model.item(i).isEnabled() for i in range(3)] == [True, True, True]
    assert page.reader.mode.currentText() == "Aprimorada" and "   ·   3 palavras   ·   " in page.reader.revision.text()
    assert "Revisão ativa nº 1 · modelo-x" in page.reader.revision.text()
    for mode, text in (("Original", "texto"), ("Estudo", "# Estudo <b>x</b>"),
                       ("Aprimorada", "texto aprimorado agora")):
        page.reader.mode.setCurrentText(mode)
        assert page.reader.text.toPlainText() == text
        page.reader.copy.click()
        assert qt_app.clipboard().text() == text and page.notice.text() == "Texto copiado."
    assert page.model.item(2)["word_count"] == 3


def test_fast_selection_runs_one_preview_and_shows_last(library_page, monkeypatch):
    from app import library
    win, page = library_page(8)
    real, lock = library.get_transcription_detail, threading.Lock()
    release, state = threading.Event(), {"now": 0, "max": 0, "ids": []}

    def slow(tid):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["ids"].append(tid)
        release.wait(5)
        with lock:
            state["now"] -= 1
        return real(tid)

    monkeypatch.setattr(library, "get_transcription_detail", slow)
    for row in range(8):
        page.open_index(page.model.index(row))
    assert not page.reader.copy.isEnabled() and not page.reader.delete.isEnabled()
    release.set()
    until(lambda: page.reader.detail)
    assert page.reader.detail["id"] == 1 and page.reader.title.text() == "Aula 00001"
    assert state["max"] == 1 and state["ids"] == [8, 1]


def test_preview_error_and_retry(library_page, monkeypatch):
    from app import library
    win, page = library_page(1)
    real = library.get_transcription_detail
    monkeypatch.setattr(library, "get_transcription_detail", lambda tid: 1 / 0)
    page.open_index(page.model.index(0))
    idle(page)
    assert page.reader.retry.isVisible() and not page.reader.delete.isEnabled() and page.reader.back.isEnabled()
    monkeypatch.setattr(library, "get_transcription_detail", real)
    page.reader.retry.click()
    idle(page)
    assert page.reader.detail["id"] == 1 and not page.reader.retry.isVisible()


def test_database_text_is_never_html_and_links_are_restricted(library_page, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel
    from gui_qt.pages import reader as module
    evil = '<img src="http://x.invalid/a.png"><b>negrito</b>'

    def setup():
        execute(*insert(1, title=evil, channel=evil, text=evil),
                *insert(2, title="t"), *insert(3, title="t"), *insert(4, title="t"),
                ("UPDATE videos SET url='file:///etc/passwd' WHERE id=2", ()),
                ("UPDATE videos SET url='javascript:alert(1)' WHERE id=3", ()),
                ("UPDATE videos SET url='/tmp/a.mp4' WHERE id=4", ()))

    opened = []
    monkeypatch.setattr(module.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    win, page = library_page(setup=setup)
    open_item(page, 1)
    assert page.reader.title.text() == page.reader.channel.text() == page.reader.text.toPlainText() == evil
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in page.findChildren(QLabel)
               if label.text())
    assert opened == []
    page.reader.url_button.click()
    assert opened == ["https://example.org/1"]
    page.reader.delete.click()
    box = dialog(page)
    assert box.textFormat() == Qt.TextFormat.PlainText and evil in box.text()
    press(page, "Cancelar")
    for tid in (2, 3, 4):
        page.reader.back.click()
        open_item(page, tid)
        assert not page.reader.url_button.isEnabled()
        page.reader.open_url()
    assert len(opened) == 1


# Ações


def test_used_toggles_only_the_shown_item(library_page):
    win, page = library_page(60)
    open_item(page, 33)
    page.reader.used.setFocus()
    for value in (1, 0):
        page.reader.used.click()
        idle(page)
        assert rows("SELECT id FROM transcriptions WHERE is_used=1") == ([(33,)] if value else [])
        assert page.model.item(33)["is_used"] is bool(value)
        assert page.reader.used.text() == ("Desmarcar como usada" if value else "Marcar como usada")
        assert page.reader.used.hasFocus()


def dependents(tid):
    return (
        ("INSERT INTO chat_sessions(id,transcription_id,title) VALUES(?,?,'c')", (tid, tid)),
        ("INSERT INTO chat_messages(session_id,role,content) VALUES(?,'user','a')", (tid,)),
        ("INSERT INTO chat_messages(session_id,role,content) VALUES(?,'user','b')", (tid,)),
        ("INSERT INTO translations(transcription_id,target_language) VALUES(?,'en')", (tid,)),
    )


def snapshot():
    return [rows(f"SELECT * FROM {t} ORDER BY id") for t in (
        "transcriptions", "transcription_revisions", "chat_sessions", "chat_messages", "translations")]


def test_delete_single_lists_impact_and_cancel_changes_nothing(library_page):
    def setup():
        seed(60)
        revise(40)
        execute(*dependents(40))

    win, page = library_page(setup=setup)
    open_item(page, 40)
    before = snapshot()
    page.reader.delete.click()
    box = dialog(page)
    assert "Aula 00040" in box.text()
    assert "Revisões: 1 · conversas: 1 · mensagens: 2 · traduções: 1" in box.text()
    assert box.defaultButton().text() == box.escapeButton().text() == "Cancelar"
    box.reject()
    idle(page)
    assert snapshot() == before and page.reader.delete.isEnabled() and page.reader.detail["id"] == 40
    page.reader.delete.click()
    press(page, "Excluir")
    idle(page)
    assert page.notice.text() == "Transcrição excluída." and page.deck.currentWidget() is page.browser
    assert 40 not in ids(page) and page.model.total == 59
    assert rows("SELECT COUNT(*) FROM transcriptions") == [(59,)]
    assert snapshot()[1:] == [[], [], [], []]


@pytest.mark.parametrize("path", ["swap", "all", "cancel_all"])
def test_delete_active_version_paths(library_page, path):
    group = {}

    def setup():
        from app.library import create_comparison_group
        from database import add_video
        seed(3)
        vid = add_video("https://example.org/grupo", title="Grupo")
        group.update(create_comparison_group(vid, active_text="ativa", alternative_text="alternativa"))

    win, page = library_page(setup=setup)
    active, other = group["active_id"], group["alternative_id"]
    assert other not in ids(page)
    open_item(page, active)
    before = snapshot()
    page.reader.delete.click()
    box = dialog(page)
    assert "versão ativa" in box.text() and "Excluir" not in [b.text() for b in box.buttons()]
    if path == "swap":
        press(page, f"Ativar nº {other}")
        idle(page)
        assert other in ids(page) and active not in ids(page)
        assert rows("SELECT id,is_effective FROM transcriptions WHERE comparison_group IS NOT NULL") == [(other, 1)]
        return
    press(page, "Excluir todas")
    until(lambda: dialog(page).windowTitle() == "Excluir todas as versões?")
    assert all(f"nº {tid}" in dialog(page).text() for tid in (active, other))
    if path == "cancel_all":
        press(page, "Cancelar")
        idle(page)
        assert snapshot() == before and page.reader.detail["id"] == active
    else:
        press(page, "Confirmar exclusão de todas")
        idle(page)
        assert ids(page) == [3, 2, 1] and page.notice.text() == "Versões excluídas."
        assert rows("SELECT COUNT(*) FROM transcriptions") == [(3,)]


def test_delete_refused_when_impact_changed_or_improving(library_page):
    from app.library import improving
    win, page = library_page(3)
    open_item(page, 2)
    with improving(2):
        page.reader.delete.click()
        idle(page)
        assert "Aprimoramento em andamento" in page.notice.text() and page.reader.delete.isEnabled()
    page.reader.delete.click()
    dialog(page)
    with improving(2):  # Começou enquanto a confirmação estava aberta.
        press(page, "Excluir")
        idle(page)
        assert "Aprimoramento em andamento" in page.notice.text()
    assert rows("SELECT COUNT(*) FROM transcriptions") == [(3,)]
    page.reader.delete.click()
    dialog(page)
    execute(*dependents(2))  # A lista mostrada ao usuário deixou de ser verdadeira.
    press(page, "Excluir")
    idle(page)
    assert rows("SELECT COUNT(*) FROM transcriptions") == [(3,)]
    assert "mudou" in page.notice.text()


def test_improvement_running_in_the_old_interface_blocks_the_new_one(library_page, monkeypatch, tmp_path):
    """Aprimoramento real no Tkinter, em outro processo; a página vem da fábrica do aplicativo."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    from gui_qt.navigation import PAGES
    win, _ = library_page(2)
    win.pages["library"] = next(p for p in PAGES if p.name == "library")
    win.stack.removeWidget(win.views.pop("library"))
    page = win.navigate("library")
    idle(page)
    started, release = tmp_path / "started", tmp_path / "release"
    code = f"""
import time, tkinter as tk
from pathlib import Path
from tkinter import ttk
import gui.tabs.library_tab as module
class Client:
    url = "local"
    def __init__(self, **k): pass
    def check_connection(self): return True
class Improver:
    def __init__(self, **k): pass
    def improve(self, *a, **k):
        Path({str(started)!r}).touch()
        while not Path({str(release)!r}).exists(): time.sleep(.02)
        raise module.TranscriptImprovementCancelled("fim")
module.OllamaClient, module.TranscriptImprover = Client, Improver
module.messagebox.showinfo = lambda *a, **k: root.after(0, root.destroy)
root = tk.Tk()
tab = module.LibraryTab(ttk.Notebook(root), app=type("App", (), dict(root=root, style=ttk.Style(root)))())
root.update()
tab.tree.selection_set("1")
tab._improve_selected()
root.mainloop()
"""
    old = subprocess.Popen([sys.executable, "-c", code], cwd=Path(__file__).parents[1],
                           env=dict(os.environ), stderr=subprocess.PIPE)
    try:
        until(lambda: started.exists() or old.poll() is not None, 20)
        if not started.exists():
            error = old.stderr.read().decode()
            if "TclError" in error and "display" in error:
                pytest.skip("Sem tela para o Tkinter")
            raise AssertionError(error)
        open_item(page, 1)
        page.reader.delete.click()
        idle(page)
        assert "Aprimoramento em andamento" in page.notice.text()
        assert rows("SELECT COUNT(*) FROM transcriptions") == [(2,)]
        release.touch()
        until(lambda: old.poll() is not None, 20)
        page.reader.delete.click()
        press(page, "Excluir")
        idle(page)
        assert rows("SELECT id FROM transcriptions") == [(2,)]
    finally:
        release.touch()
        old.kill()
        old.wait()


def test_failed_action_releases_buttons(library_page, monkeypatch):
    from app import library
    win, page = library_page(2)
    open_item(page, 1)

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(library, "set_transcription_used", locked)
    page.reader.used.click()
    idle(page)
    assert "database is locked" in page.notice.text()
    assert page.reader.used.isEnabled() and page.reader.used.text() == "Marcar como usada"


# Teclado, acessibilidade, temas e volume


def test_keyboard_path_names_and_focus(library_page):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QComboBox, QLineEdit, QPlainTextEdit, QPushButton
    from gui_qt.theme import DARK, LIGHT
    win, page = library_page(60)
    QTest.keyClick(page.view, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert page.search.hasFocus()
    seen = []
    for _ in range(12):
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
        seen.append(QApplication.focusWidget())
    assert {page.language, page.cards, page.compact, page.reload, page.view} <= set(seen)
    page.view.setFocus()
    QTest.keyClick(page.view, Qt.Key.Key_Home)
    QTest.keyClick(page.view, Qt.Key.Key_Right)
    assert page.view.currentIndex().row() == 1
    QTest.keyClick(page.view, Qt.Key.Key_Return)
    idle(page)
    assert page.reader.detail["id"] == 59 and page.reader.back.hasFocus()
    QTest.keyClick(page.reader.back, Qt.Key.Key_Space)
    assert page.view.hasFocus() and page.view.currentIndex().row() == 1
    for kind in (QPushButton, QComboBox, QLineEdit, QPlainTextEdit):
        for widget in page.findChildren(kind):
            assert widget.accessibleName(), widget
    assert page.view.accessibleName()
    assert "Aula 00060" in page.model.index(0).data(Qt.ItemDataRole.AccessibleTextRole)
    for widget in (page.search, page.cards, page.view):
        for value in (LIGHT, DARK):
            win.apply_theme(value)
            page.reload.setFocus()
            plain = widget.grab().toImage()
            widget.setFocus()
            assert widget.grab().toImage() != plain


@pytest.mark.parametrize("cards", [True, False])
def test_layout_sizes_themes_and_long_text(library_page, cards):
    from gui_qt.theme import DARK, LIGHT
    win, page = library_page(setup=lambda: seed(60, title="Título muito longo " * 30, channel="Canal " * 60))
    page.set_mode(cards)
    for value in (LIGHT, DARK):
        win.apply_theme(value)
        assert page.view.delegate.dark is (value == DARK)
        for size in ((1000, 650), (1366, 768), (1920, 1080)):
            win.resize(*size)
            idle(page)
            assert (win.width(), win.height()) == size
            first, last = (page.view.visualRect(page.model.index(i)) for i in (0, 1))
            assert page.view.viewport().rect().contains(first.topRight()) and first.width() > 200
            assert not first.intersects(last)
            for button in (page.clear, page.cards, page.compact, page.reload):
                assert button.width() >= button.sizeHint().width()
    open_item(page, 60)
    win.resize(1000, 650)
    assert win.width() == 1000 and page.reader.text.height() > 150


def test_cover_provider_receives_items_and_fallback_is_stable(library_page):
    from PySide6.QtGui import QColor, QPixmap
    asked = set()
    red = QPixmap(64, 36)
    red.fill(QColor("red"))

    def provider(item, size):
        asked.add(item["id"])
        return red if item["id"] == 12 else None

    win, page = library_page(12, cover_provider=provider)
    image = page.view.viewport().grab().toImage()
    assert 12 in asked
    cell = page.view.visualRect(page.model.index(0))
    assert image.pixelColor(cell.x() + cell.width() // 2, cell.y() + 40) == QColor("red")
    assert page.view.viewport().grab().toImage() == image


def test_10000_items_do_not_load_at_once(library_page):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QWidget
    win, page = library_page(10000)
    assert page.model.rowCount() == 50 and page.model.total == 10000
    widgets = len(page.findChildren(QWidget))
    QTest.keyClick(page.view, Qt.Key.Key_End)
    idle(page)
    assert ids(page) == list(range(10000, 0, -1))
    assert len(page.findChildren(QWidget)) == widgets


@pytest.mark.parametrize("theme", ["Dark (Custom)", "Light (Custom)"])
def test_only_the_item_gets_a_border_when_a_list_has_focus(library_page, theme):
    from PySide6.QtWidgets import QApplication, QLineEdit

    from gui_qt.models.rows import Row, RowsModel
    from gui_qt.navigation import Page
    from gui_qt.pages import new_transcription
    from gui_qt.widgets.page import CardPage
    from gui_qt.widgets.rows_view import RowsView

    def edge(view):
        """As cores do contorno da lista; o item não chega até ele."""
        QApplication.processEvents()
        image = view.grab().toImage()
        wide, high = image.width() - 1, image.height() - 1
        return {image.pixel(x, y) for x in range(wide + 1) for y in (0, 1, high - 1, high)} | {
            image.pixel(x, y) for x in (0, 1, wide - 1, wide) for y in range(high + 1)}

    def create(window):  # a base das telas Fila, Histórico e Converter mídia
        page = CardPage(window)
        page.other, page.list = QLineEdit(), RowsView(page, "Lista")
        page.list.setModel(RowsModel(page))
        page.list.show_rows([Row("a", "Aula", "", "Na fila")])
        page.body.addWidget(page.other)
        page.body.addWidget(page.list)
        page.restyle(window.theme)
        page.list.delegate.dark = theme.startswith("Dark")  # cada tela faz isso
        return page

    win, page = library_page(1)
    win.apply_theme(theme)
    win.pages["queue"] = Page("queue", "Fila", "queue", create)
    # "Nova transcrição" já foi aberta pela janela de teste com uma tela vazia.
    win.pages["history"] = Page("history", "Nova transcrição", "download", new_transcription.create_page)
    cards, new, review = win.navigate("queue"), win.navigate("history"), page.revisions
    for name, view, other in (("library", page.view, page.search), ("queue", cards.list, cards.other),
                              ("history", new.recent, new.field), ("library", review.list, review.back)):
        win.navigate(name)
        if view is review.list:
            page.deck.setCurrentWidget(review)
            review.model.replace([Row("a", "Mudança", "", "Aplicar")])
            review.body.show()
        until(lambda: view.isVisible() and view.model().rowCount() and not win.bridge._pending)
        index = view.model().index(0)
        view.setCurrentIndex(index)
        other.setFocus()
        plain = edge(view)
        view.setFocus()
        until(view.hasFocus)
        assert edge(view) == plain and len(plain) == 1
        # O item em foco tem uma borda da cor de destaque.
        image, area = view.viewport().grab().toImage(), view.visualRect(index)
        accent = "#64e7c5" if theme.startswith("Dark") else "#006a55"
        middle = area.center().x()
        assert accent in {image.pixelColor(middle, area.y() + y).name() for y in range(8)}
