"""Tela de Nova transcrição: fila e executor reais em banco isolado, sem rede."""

import sqlite3
import threading
import time

import pytest

from test_qt_shell import qt_app, window_factory

VIDEO = "https://www.youtube.com/watch?v=abcdefghijk"


def until(predicate, timeout=10):
    """Espera sem prender o interpretador: QTest.qWait atrasa as threads do executor e da ponte."""
    from PySide6.QtCore import QCoreApplication, QEvent
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "Evento do Qt não recebido"
        QCoreApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(.003)


@pytest.fixture
def page(window_factory, monkeypatch, qt_app):
    from app import jobs
    from config import Config
    from database import init_database
    from gui_qt.navigation import PAGES
    from gui_qt.pages import new_transcription as module

    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    monkeypatch.setattr(module, "ACTIVE_MS", 30)
    monkeypatch.setattr(module, "IDLE_MS", 60)
    monkeypatch.setattr(module, "available_browsers", lambda: {"firefox": "Firefox"})
    monkeypatch.setattr(module.settings, "get_all_settings", lambda: {
        "whisper_language": "portuguese", "keep_audio": "1"})
    qt_app.clipboard().clear()
    Config._instance = None
    jobs.set_process_function(lambda job: {"status": "done"})
    win = window_factory(PAGES, wait=False)
    init_database()
    until(win.isVisible)
    page = win.views["new_transcription"]
    until(lambda: page.session.count() == 3)
    yield page
    jobs.stop_worker_loop(timeout=5)
    # A tela consulta o banco até a janela fechar: só depois soltar a configuração.
    monkeypatch.setattr(jobs, "has_active_work", lambda: False)
    win.close()
    until(lambda: win._finished)
    jobs.set_process_function(None)
    Config._instance = None


def rows(sql, *params):
    from config import Config
    db = sqlite3.connect(str(Config().db_path), timeout=10)
    try:
        with db:
            return db.execute(sql, params).fetchall()
    finally:
        db.close()


def send(page, *lines, start=True):
    page.field.set_lines(lines)
    page.submit(start)


def dialog(page, pick=None):
    from PySide6.QtWidgets import QMessageBox
    found = []

    def visible():
        found[:] = [box for box in page.findChildren(QMessageBox) if box.isVisible()]
        return found

    until(visible)
    box = found[0]
    if pick:
        next(b for b in box.buttons() if pick in b.text()).click()
        until(lambda: not box_alive(box))
    return box


def box_alive(box):
    try:
        return box.isVisible()
    except RuntimeError:
        return False


def finished(page, count):
    until(lambda: page.counts.total() == count and page._started is None, 15)


class Lookup:
    """Consulta de links simulada: {url: [itens] ou None para falha}."""

    def __init__(self, answers=None, hold=False):
        self.answers, self.calls, self.hold = answers or {}, [], hold

    def submit(self, inputs, **options):
        from types import SimpleNamespace as N
        url = inputs[0]
        self.calls.append((url, options))
        links = self.answers.get(url, [url])
        items = [N(url=link, title=f"Título {i}") for i, link in enumerate(links or [])]
        result = N(status="running" if self.hold else "done" if links else "failed", items=items)
        return N(snapshot=lambda: result, cancel=lambda: setattr(self, "cancelled", True))


def test_mixed_entries_keep_invalid_ones_in_the_field(page, tmp_path):
    page.resolver = Lookup()
    audio = tmp_path / "aula com espaço.mp3"
    audio.write_bytes(b"x")
    note = tmp_path / "nota.txt"
    note.write_text("x")
    send(page, VIDEO, audio.as_uri(), str(note), str(tmp_path), "/nada/a.mp4", "qualquer coisa")
    finished(page, 2)
    assert rows("SELECT input_type, input_value, status FROM jobs ORDER BY position") == [
        ("url", VIDEO, "done"), ("local", str(audio), "done")]
    assert page.field.lines() == [str(note), str(tmp_path), "/nada/a.mp4", "qualquer coisa"]
    text = page.notice.text()
    assert "2 itens adicionados" in text and "nota.txt (não é áudio nem vídeo)" in text and "mais 1" in text
    assert page.card.status.text() == "Terminado: 2 concluídos."
    batch = rows("SELECT DISTINCT batch_id FROM jobs")
    assert len(batch) == 1 and batch[0][0]


def test_links_separated_by_spaces_are_separate_items():
    pytest.importorskip("PySide6")
    from gui_qt.pages.new_transcription import read_lines
    entries = read_lines([f"{VIDEO} https://exemplo.org/b", "https://www.youtube.com/playlist?list=PL1",
                          f"{VIDEO}&list=PL1"])
    assert [entry.kind for entry in entries] == ["video", "external", "list", "video_in_list"]


def test_each_submission_freezes_its_own_options(page, monkeypatch):
    from app import queue
    page.resolver = Lookup()
    assert (page.language.currentText(), page.keep_audio.isChecked()) == ("Português", True)
    send(page, VIDEO, start=False)
    until(lambda: rows("SELECT count(*) FROM jobs")[0][0] == 1 and page.start.isEnabled())
    page.language.setCurrentIndex(page.language.findData("en"))
    page.cleaning.setCurrentIndex(page.cleaning.findData("speech"))
    page.session.setCurrentIndex(page.session.findData("firefox"))
    page.keep_audio.setChecked(False)
    page.keep_video.setChecked(True)
    page.quality.setCurrentIndex(page.quality.findData(720))
    send(page, "https://exemplo.org/b", start=False)
    until(lambda: rows("SELECT count(*) FROM jobs")[0][0] == 2)
    first, second = (item.options for item in queue.list_items(statuses=["draft"]))
    assert (first["language"], first["keep_audio"], first["video_max_height"]) == ("pt", True, None)
    assert first["browser_name"] is None
    assert (second["language"], second["asr_audio_preprocess"], second["keep_audio"]) == ("en", "speech", False)
    assert (second["keep_video"], second["video_max_height"]) == (True, 720)
    assert (second["cookie_source"], second["browser_name"]) == ("browser", "firefox")
    assert page.resolver.calls[-1][1]["cookies_path"] == "browser:firefox"
    # Reabrir a tela não desfaz o que o usuário escolheu.
    page._touched.update({page.language, page.keep_audio})
    page.window_.navigate("queue")
    page.window_.navigate("new_transcription")
    until(lambda: not page.bridge._pending or not page._observing)
    assert page.language.currentData() == "en" and not page.keep_audio.isChecked()


def test_playlist_is_counted_and_confirmed(page):
    url = "https://www.youtube.com/playlist?list=PL1"
    links = [f"https://www.youtube.com/watch?v=video{i:06}" for i in range(3)]
    page.resolver = Lookup({url: links})
    send(page, url)
    assert "3 itens" in dialog(page).text()
    dialog(page, "Cancelar")
    assert rows("SELECT count(*) FROM jobs") == [(0,)] and page.field.lines() == [url]
    page.submit(True)
    dialog(page, "Adicionar os 3")
    finished(page, 3)
    assert [r[0] for r in rows("SELECT input_value FROM jobs ORDER BY position")] == links


@pytest.mark.parametrize("choice, whole", [("Só o vídeo", False), ("A lista inteira", True)])
def test_video_inside_a_list_asks_what_to_do(page, choice, whole):
    page.resolver = Lookup()
    send(page, f"{VIDEO}&list=PL1")
    dialog(page, choice)
    finished(page, 1)
    assert page.resolver.calls[0][1]["expand_watch_list"] is whole


@pytest.mark.parametrize("session, opened", [("", True), ("none", False), ("firefox", True)])
def test_private_list_uses_the_session_of_the_submission(page, monkeypatch, tmp_path, session, opened):
    """Resolvedor real: só a resposta do yt-dlp é simulada."""
    from core import download_process
    from database import set_setting
    cookies = tmp_path / "cookies da conta.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    set_setting("cookies_path", str(cookies))
    seen = []

    def private(op, url, opts, **_):
        seen.append((opts.get("cookiefile"), opts.get("cookiesfrombrowser")))
        if not any(seen[-1]):
            raise download_process.DownloadSubprocessError("Private playlist")
        return {"entries": [{"id": f"video{i:06}", "title": f"Aula {i}"} for i in range(2)]}

    monkeypatch.setattr(download_process, "run_ytdlp_subprocess", private)
    page.session.setCurrentIndex(page.session.findData(session))
    url = "https://www.youtube.com/playlist?list=PL123456789"
    send(page, url, start=False)
    if opened:
        dialog(page, "Adicionar os 2")
        until(lambda: "2 itens guardados" in page.notice.text())
    else:
        until(lambda: "lista vazia ou sem acesso" in page.notice.text())
        assert page.field.lines() == [url]
    assert rows("SELECT count(*) FROM jobs") == [(2 if opened else 0,)]
    assert seen == [{"": (str(cookies), None), "none": (None, None), "firefox": (None, ["firefox"])}[session]]


def test_whole_list_that_fails_is_not_replaced_by_the_video(page, monkeypatch):
    from core import download_process

    def broken(*_, **__):
        raise download_process.DownloadSubprocessError("falha simulada")

    monkeypatch.setattr(download_process, "run_ytdlp_subprocess", broken)
    url = f"{VIDEO}&list=PL123456789"
    other = "https://youtu.be/lmnopqrstuv"
    send(page, url, other, start=False)
    dialog(page, "A lista inteira")
    until(lambda: "lista vazia ou sem acesso" in page.notice.text())
    assert page.field.lines() == [url] and page.notice.property("level") == "error"
    assert rows("SELECT input_value FROM jobs") == [("https://www.youtube.com/watch?v=lmnopqrstuv",)]
    page.submit(False)
    dialog(page, "Só o vídeo")
    until(lambda: not page.field.lines())
    assert rows("SELECT count(*) FROM jobs") == [(2,)]


def test_failed_lookup_adds_nothing_and_lookup_can_be_cancelled(page):
    url = "https://www.youtube.com/playlist?list=PL1"
    page.resolver = Lookup({url: None})
    send(page, url)
    until(lambda: "lista vazia ou sem acesso" in page.notice.text())
    assert page.field.lines() == [url] and page.start.isEnabled()
    page.resolver = Lookup(hold=True)
    page.submit(True)
    until(lambda: page.resolver.calls)
    page.cancel_lookup()
    until(lambda: getattr(page.resolver, "cancelled", False))
    assert page.start.isEnabled() and "Nada foi adicionado" in page.notice.text()
    assert rows("SELECT count(*) FROM jobs") == [(0,)]


def test_clipboard_offer_keyboard_and_paste(page, qt_app):
    from PySide6.QtCore import QMimeData, Qt, QUrl
    from PySide6.QtTest import QTest
    page.resolver = Lookup()
    page.submit(True)
    assert "Cole um link" in page.notice.text()
    qt_app.clipboard().setText(VIDEO)
    page.submit(False)
    assert VIDEO in dialog(page).text()
    dialog(page, "Usar link")
    until(lambda: rows("SELECT status FROM jobs") == [("draft",)] and page.start.isEnabled())
    # O link já usado não volta sozinho ao campo; um novo entra.
    page.offer_clipboard()
    assert not page.field.lines()
    qt_app.clipboard().setText("https://exemplo.org/b")
    page.offer_clipboard()
    assert page.field.lines() == ["https://exemplo.org/b"]
    page.window_.activateWindow()
    page.field.setFocus()
    until(page.field.hasFocus)
    QTest.keyClick(page.field, Qt.Key.Key_Escape)
    assert not page.field.lines()
    data = QMimeData()
    data.setUrls([QUrl("https://exemplo.org/c"), QUrl.fromLocalFile("/tmp/a b.mp3")])
    page.field.insertFromMimeData(data)
    assert page.field.lines() == ["https://exemplo.org/c", "/tmp/a b.mp3"]
    page.field.set_lines(["https://exemplo.org/d"])
    QTest.keyClick(page.field, Qt.Key.Key_Return)
    finished(page, 1)


def test_cancel_one_item_or_the_whole_batch(page):
    from app import jobs
    page.resolver = Lookup()
    running = threading.Event()

    def process(job):
        running.set()
        while not jobs.get_job(job.id).cancel_requested_at:
            time.sleep(.02)
        return {"status": "cancelled"}

    jobs.set_process_function(process)
    send(page, *(f"https://exemplo.org/{i}" for i in range(3)))
    until(lambda: running.is_set() and page.window_.active_job_id)
    first = page.current
    until(lambda: "2 itens aguardando a vez" in page.card.status.text())
    running.clear()
    page.ask_cancel()
    dialog(page, "Só este item")
    until(lambda: page.current != first and running.is_set())
    page.ask_cancel()
    dialog(page, "Todos os 2")
    finished(page, 3)
    assert page.counts["cancelled"] == 3 and page.window_.active_job_id is None
    assert {r[0] for r in rows("SELECT status FROM jobs")} == {"cancelled"}


def test_failure_shows_the_reason_and_the_batch_continues(page):
    from app import jobs
    page.resolver = Lookup()

    def process(job):
        if job.input_value.endswith("/0"):
            raise RuntimeError("Sem acesso ao site")
        jobs.append_log(job.id, "✅ Download: Título real")
        return {"status": "done", "outcome": "skipped_duplicate"}

    jobs.set_process_function(process)
    send(page, "https://exemplo.org/0", "https://exemplo.org/1")
    finished(page, 2)
    assert page.card.status.text() == "Terminado: 1 ignorados, 1 com falha. Veja o motivo no log."
    log = page.card.log.content()
    assert "Falhou: Sem acesso ao site" in log and "Ignorado: já existe" in log


def test_job_of_another_process_is_followed(page, tmp_path):
    import os
    import subprocess
    import sys
    from app import jobs
    from utils.runtime_stats import get_process_start_token
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        jid = jobs.create_job(url="https://exemplo.org/outro", auto_start=False)
        rows("UPDATE jobs SET status='running', executor_pid=?, executor_started_at=?, worker_id='outro', "
             "started_at=datetime('now','localtime'), heartbeat_at=datetime('now','localtime') WHERE id=?",
             other.pid, get_process_start_token(other.pid), jid)
        until(lambda: page.current == jid and "Em outro processo" in page.card.status.text())
        assert page.window_.active_job_id is None  # fechar a janela não cancela o trabalho alheio
        rows("UPDATE jobs SET progress_json=? WHERE id=?", '{"stage":"download","percent":40}', jid)
        until(lambda: "atualizado há" in page.card.status.text())
        rows("UPDATE jobs SET heartbeat_at=datetime('now','localtime','-10 minutes') WHERE id=?", jid)
        until(lambda: "sem resposta há" in page.card.status.text() and page.card.stalled.isVisible())
        rows("UPDATE jobs SET status='done', finished_at=datetime('now','localtime') WHERE id=?", jid)
        finished(page, 1)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_confirmation_is_announced_and_completion_refreshes_library(page, monkeypatch):
    from app import interactions, jobs
    page.resolver = Lookup()
    library = page.window_.navigate("library")
    refreshed = []
    monkeypatch.setattr(library, "resync", lambda: refreshed.append(True))
    interactions.reset_interactions()
    pending = []
    # A janela do teste não registra o atendente; aqui ele só guarda o pedido.
    interactions.InteractionManager.register_handler(interactions._default_manager, pending.append)

    def process(job):
        answer = interactions.request_interaction("duplicate_url", job_id=job.id, title="Repetido", message="Refazer?")
        return {"status": "done" if answer.accepted else "failed"}

    jobs.set_process_function(process)
    try:
        send(page, VIDEO)
        until(lambda: "Aguardando sua confirmação" in page.card.status.text())
        assert interactions.answer(pending[0].id, "reprocess")
        finished(page, 1)
        assert page.card.status.text() == "Concluído." and refreshed
    finally:
        interactions.InteractionManager.unregister_handler(interactions._default_manager)


def test_controls_fit_the_smallest_window_and_have_names(page, qt_app):
    from PySide6.QtWidgets import QAbstractButton, QComboBox
    page.window_.resize(1000, 650)
    page.keep_video.setChecked(True)
    page.card.show()
    page.card._toggle()
    qt_app.processEvents()
    width = page.scroll.viewport().width()
    assert page.scroll.widget().width() <= width
    for widget in page.findChildren(QAbstractButton) + page.findChildren(QComboBox):
        if widget.isVisible() and widget.window() is page.window_:
            assert widget.accessibleName() or widget.text()
            assert widget.mapTo(page.scroll.widget(), widget.rect().topRight()).x() <= width


def test_paused_download_frees_the_screen_and_is_followed_again(page, monkeypatch):
    """O executor devolve o item à fila: a tela larga o cartão e avisa onde retomar."""
    from app import jobs, queue
    go, paused = threading.Event(), []

    def work(job):
        if not paused:
            jobs.update_progress(job.id, {"stage": "download", "percent": 30, "download_active": True})
            go.wait(10)
            return {"status": "paused"}
        return {"status": "done"}

    jobs.set_process_function(work)
    monkeypatch.setattr(jobs, "can_pause_download", lambda job: bool(job) and not paused)
    monkeypatch.setattr(jobs, "pause_download", lambda job_id: paused.append(job_id) or go.set() or True)
    page.resolver = Lookup()
    send(page, VIDEO)
    until(lambda: page.card.hold.isVisible())
    page.card.hold.click()
    until(lambda: "Retome na Fila" in page.card.status.text())
    assert rows("SELECT status, paused_at IS NOT NULL, attempt FROM jobs") == [("queued", 1, 1)]
    assert page.window_.active_job_id is None and not page.card.hold.isVisible() and page.start.isEnabled()
    queue.resume_item(paused[0])
    page.poll()
    finished(page, 1)
    assert rows("SELECT status FROM jobs") == [("done",)]


def test_output_folder_opens_or_explains_why_not(page, monkeypatch, tmp_path):
    from gui_qt.pages import new_transcription as module
    from PySide6.QtWidgets import QPushButton
    opened = []
    monkeypatch.setattr(module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or len(opened) == 1)
    folder = tmp_path / "saída com espaço"
    monkeypatch.setattr(module.settings, "get_setting_value", lambda key, default=None: str(folder))
    button = next(b for b in page.findChildren(QPushButton) if b.accessibleName() == "Abrir a pasta de saída")
    button.click()
    until(lambda: "ainda não existe" in page.notice.text())
    assert not opened
    folder.mkdir()
    button.click()
    until(lambda: opened == [str(folder)])
    button.click()
    until(lambda: "Nenhum aplicativo" in page.notice.text())
