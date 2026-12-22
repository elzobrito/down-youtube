"""Tela da Fila: banco e executor reais em pasta isolada, sem rede."""

import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from test_qt_new_transcription import VIDEO, Lookup, dialog, rows, until
from test_qt_shell import qt_app, window_factory


def link(n):
    return f"https://www.youtube.com/watch?v=fila{n:07}"


@pytest.fixture
def page(window_factory, monkeypatch, qt_app):
    from app import jobs
    from config import Config
    from database import init_database
    from gui_qt.navigation import PAGES
    from gui_qt.pages import new_transcription, queue as module

    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    for target in (module, new_transcription):
        monkeypatch.setattr(target, "ACTIVE_MS", 30)
        monkeypatch.setattr(target, "IDLE_MS", 60)
    monkeypatch.setattr(new_transcription, "available_browsers", lambda: {})
    qt_app.clipboard().clear()
    Config._instance = None
    jobs.set_process_function(lambda job: {"status": "done"})
    win = window_factory(PAGES, wait=False)
    init_database()
    until(win.isVisible)
    page = win.navigate("queue")
    until(lambda: page._seen is not None)
    yield page
    jobs.stop_worker_loop(timeout=5)
    monkeypatch.setattr(jobs, "has_active_work", lambda: False)
    win.close()
    until(lambda: win._finished)
    jobs.set_process_function(None)
    Config._instance = None


def fill(page, count, **options):
    from app import queue
    ids = queue.add_items([link(n) for n in range(count)], **options)
    page.poll()
    until(lambda: len(page.model.rows) >= count)
    return ids


def ids_of(page):
    return [row.id for row in page.model.rows]


def states(page):
    return [row.state for row in page.model.rows]


def select(page, *ids):
    page.list.select(ids, ids[-1])
    until(lambda: len(page.list.selected()) == len(ids))


def click(button):
    until(button.isEnabled)
    button.click()


class Hold:
    """Executor que segura o item até `go` ou um cancelamento."""

    def __init__(self, **progress):
        self.go, self.progress, self.started = threading.Event(), progress, []

    def __call__(self, job):
        from app import jobs
        self.started.append(job.id)
        if self.progress:
            jobs.update_progress(job.id, self.progress)
        while not self.go.wait(.01):
            if jobs._stop_event.is_set() or jobs.get_job(job.id).cancel_requested_at:
                return {"status": "cancelled"}
        return {"status": "done"}


def test_add_by_enter_keeps_what_was_not_accepted(page, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page.resolver = type(page.resolver)(Lookup({"https://www.youtube.com/playlist?list=PL1": [link(1), link(2)]}))
    audio = tmp_path / "aula.mp3"
    audio.write_bytes(b"x")
    page.field.set_lines([VIDEO, "https://www.youtube.com/playlist?list=PL1", str(audio), "nada"])
    QTest.keyClick(page.field, Qt.Key.Key_Return)
    until(lambda: len(page.model.rows) == 4)
    assert rows("SELECT input_type, status FROM jobs ORDER BY position") == [
        ("url", "draft"), ("url", "draft"), ("url", "draft"), ("local", "draft")]
    assert page.field.lines() == ["nada"] and "4 itens adicionados" in page.notice.text()
    assert page.model.rows[3].title == "aula.mp3" and not page.resolver.service.calls[1:]
    QTest.keyClick(page.field, Qt.Key.Key_Escape)
    assert page.field.lines() == []


def test_import_list_ignores_blanks_and_comments(page, tmp_path):
    page.resolver = type(page.resolver)(Lookup())
    page.field.set_lines(["rascunho"])
    listed = tmp_path / "lista.txt"
    listed.write_text(f"\ufeff# aulas\n\n{link(1)}\n  {link(2)}  \n#{link(3)}\n", encoding="utf-8")
    page.import_file(str(listed))
    until(lambda: len(page.model.rows) == 2)
    assert page.field.lines() == ["rascunho"]
    listed.write_bytes(b"\xff\xfe\x00")
    page.import_file(str(listed))
    until(lambda: "UTF-8" in page.notice.text())
    listed.write_text("# só comentário\n")
    page.import_file(str(listed))
    until(lambda: "não tem links" in page.notice.text())
    assert len(ids_of(page)) == 2


def test_order_changes_by_button_key_and_drag(page):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    a, b, c, d = fill(page, 4)

    def becomes(*order):
        until(lambda: ids_of(page) == list(order) and not page._busy)
        assert [i for i, in rows("SELECT id FROM jobs ORDER BY position")] == list(order)

    select(page, c, d)
    click(page.up)
    becomes(a, c, d, b)
    assert [row.id for row in page.list.selected()] == [c, d]
    page.list.setFocus()
    QTest.keyClick(page.list, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
    becomes(a, b, c, d)
    select(page, d)
    click(page.top)
    becomes(d, a, b, c)
    page.list.dropped.emit(2)
    becomes(a, d, b, c)
    page.list.dropped.emit(1)  # no mesmo lugar
    page.list.dropped.emit(4)
    becomes(a, b, c, d)


def drag(view, source, target):
    """O gesto de verdade: aperta, move e solta. O arraste do Qt tem laço próprio, daí os tempos marcados."""
    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtTest import QTest
    window = view.window().windowHandle()

    def at(row, down):
        rect = view.visualRect(view.model().index(row))
        point = QPoint(rect.center().x(), rect.top() + round(rect.height() * down))
        return view.viewport().mapTo(view.window(), point)

    start, end = at(source, .5), at(*target)
    steps = [lambda: QTest.mousePress(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)]
    steps += [lambda part=part: QTest.mouseMove(window, start + (end - start) * part / 10) for part in range(1, 11)]
    steps += [lambda: QTest.mouseRelease(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)]
    done = []
    for i, step in enumerate(steps + [lambda: done.append(True)]):
        QTimer.singleShot(60 * i, step)
    until(lambda: done)


def test_dragging_with_the_mouse_changes_the_order(request, qt_app):
    if qt_app.platformName() == "offscreen":  # sem arraste: repete este teste em uma tela virtual própria
        if not shutil.which("xvfb-run"):
            pytest.skip("precisa do xvfb-run")
        env = {k: v for k, v in os.environ.items() if k != "WAYLAND_DISPLAY"}
        run = subprocess.run(["xvfb-run", "-a", sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                              f"{__file__}::{request.node.name}"], env={**env, "QT_QPA_PLATFORM": "xcb"},
                             capture_output=True, text=True, timeout=120)
        assert run.returncode == 0 and "1 passed" in run.stdout, run.stdout[-2000:] + run.stderr[-500:]
        return
    page = request.getfixturevalue("page")
    a, b, c, d = fill(page, 4)

    def becomes(*order):
        until(lambda: ids_of(page) == list(order) and not page._busy)
        assert [i for i, in rows("SELECT id FROM jobs ORDER BY position")] == list(order)

    drag(page.list, 0, (2, .8))  # para depois do terceiro
    becomes(b, c, a, d)
    drag(page.list, 3, (0, .2))  # para antes do primeiro
    becomes(d, b, c, a)


def test_process_all_or_only_the_selected(page):
    a, b, c = fill(page, 3)
    select(page, b)
    from PySide6.QtWidgets import QMenu
    menu = QMenu(page)
    page._menu(menu)
    only = next(item for item in menu.actions() if item.text() == "Processar só este")
    only.trigger()
    until(lambda: rows("SELECT id FROM jobs WHERE status = 'done'") == [(b,)])
    until(lambda: ids_of(page) == [a, c])
    click(page.process)
    until(lambda: not page.model.rows)
    assert rows("SELECT count(*) FROM jobs WHERE status = 'done'") == [(3,)]
    assert page.empty.isVisible() and not page.list.isVisible()


def test_failure_shows_reason_and_attempts_and_can_be_retried(page):
    from app import jobs
    broken = [True]

    def work(job):
        return {"status": "failed", "error_message": "Vídeo indisponível"} if broken else {"status": "done"}

    jobs.set_process_function(work)
    fill(page, 1)
    click(page.process)
    until(lambda: states(page) == ["Falhou"])
    assert "Vídeo indisponível" in page.model.rows[0].detail and "1 com falha" in page.summary.text()
    click(page.process)
    until(lambda: rows("SELECT attempt, status FROM jobs") == [(2, "failed")])
    until(lambda: "Tentativa 2" in page.model.rows[0].detail)
    broken.clear()
    click(page.process)
    until(lambda: not page.model.rows)


def test_queue_pause_lets_the_running_item_finish(page):
    from app import jobs
    hold = Hold()
    jobs.set_process_function(hold)
    a, b = fill(page, 2)
    click(page.process)
    until(lambda: hold.started == [a] and page.hold.isVisible())
    click(page.hold)
    until(lambda: states(page) == ["Em execução", "Fila pausada"])
    hold.go.set()
    until(lambda: ids_of(page) == [b])
    time.sleep(.2)
    assert hold.started == [a] and page.release.isVisible()
    click(page.release)
    until(lambda: not page.model.rows)
    assert hold.started == [a, b]


def test_item_pause_skips_it_until_resumed(page):
    from app import jobs
    hold = Hold()
    jobs.set_process_function(hold)
    a, b, c = fill(page, 3)
    click(page.process)
    until(lambda: hold.started == [a] and states(page)[1:] == ["Aguardando a vez"] * 2)
    select(page, b)
    click(page.pause)
    until(lambda: states(page)[1] == "Pausado")
    hold.go.set()
    until(lambda: ids_of(page) == [b])
    assert page.pause.text() == "Retomar"
    click(page.pause)
    until(lambda: not page.model.rows)
    assert hold.started == [a, c, b]


def test_download_pause_button_follows_what_is_possible(page, monkeypatch):
    from app import jobs
    hold = Hold(stage="download", percent=42, downloaded_mb=1.5, total_mb=3)
    jobs.set_process_function(hold)
    allowed, asked = [], []
    monkeypatch.setattr(jobs, "can_pause_download", lambda job: bool(allowed))
    monkeypatch.setattr(jobs, "pause_download", lambda job_id: asked.append(job_id) or True)
    a, = fill(page, 1)
    click(page.process)
    until(lambda: states(page) == ["Download 42%"])
    select(page, a)
    assert page.pause.text() == "Pausar download" and not page.pause.isEnabled()
    assert "Use Cancelar" in page.pause.toolTip() and not page.remove.isEnabled()
    allowed.append(1)
    until(page.pause.isEnabled)
    click(page.pause)
    until(lambda: asked == [a])
    click(page.cancel)
    until(lambda: rows("SELECT status FROM jobs") == [("cancelled",)])


def test_remove_one_several_and_one_that_already_started(page):
    from app import queue
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    a, b, c, d = fill(page, 4)
    select(page, a)
    page.list.setFocus()
    QTest.keyClick(page.list, Qt.Key.Key_Delete)
    until(lambda: ids_of(page) == [b, c, d])
    select(page, b, c)
    page.remove.click()
    queue.remove_item(b)
    dialog(page, "Remover")
    until(lambda: ids_of(page) == [d])
    assert "já tinha começado" in page.notice.text()


def test_clear_asks_first_and_keeps_failures(page):
    from app import queue
    a, b = fill(page, 2)
    queue.process_queue([a], auto_start=False)
    rows("UPDATE jobs SET status = 'failed' WHERE id = ?", a)
    page.poll()
    until(lambda: states(page)[0] == "Falhou")
    page.clear.click()
    assert "1 item" in dialog(page, "Cancelar").text()
    assert len(rows("SELECT id FROM jobs")) == 2
    page.clear.click()
    dialog(page, "Limpar")
    until(lambda: ids_of(page) == [a])


def test_paused_queue_survives_a_restart(page):
    from app import jobs, queue
    ids = fill(page, 2)
    queue.process_queue(auto_start=False)
    queue.pause_queue()
    threading.Thread(target=jobs.start_worker_loop).start()  # o aplicativo aberto de novo
    page.poll()
    until(lambda: states(page) == ["Fila pausada"] * 2)
    time.sleep(.3)
    assert [s for s, in rows("SELECT status FROM jobs")] == ["queued", "queued"]
    click(page.release)
    until(lambda: not page.model.rows)
    assert len(ids) == 2


def test_a_thousand_items_stay_responsive(page):
    ids = fill(page, 1000)
    select(page, ids[500])
    worst, last = 0, time.perf_counter()
    end = time.monotonic() + 1
    from PySide6.QtWidgets import QApplication
    while time.monotonic() < end:
        QApplication.processEvents()
        now = time.perf_counter()
        worst, last = max(worst, now - last), now
        time.sleep(.001)
    assert worst < .25
    click(page.top)
    until(lambda: ids_of(page)[0] == ids[500] and not page._busy)
    assert [row.id for row in page.list.selected()] == [ids[500]]


def test_hidden_page_does_not_read_the_database(page):
    page.window_.navigate("history")
    until(lambda: page._observing is None)
    assert not page._timer.isActive()


def test_copy_names_and_smallest_window(page, qt_app):
    from PySide6.QtWidgets import QAbstractButton
    a, b = fill(page, 2)
    select(page, a, b)
    page.copy_button.click()
    assert qt_app.clipboard().text() == f"{link(0)}\n{link(1)}"
    page.window_.resize(page.window_.minimumSize())
    qt_app.processEvents()
    for button in page.findChildren(QAbstractButton):
        if button.isVisible():
            assert button.accessibleName() or button.text()
            right = button.mapTo(page, button.rect().topRight()).x()
            assert right <= page.width(), button.text()
    assert page.minimumSizeHint().width() <= page.width()
