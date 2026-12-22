"""Tela do Histórico: banco real em pasta isolada."""

import pytest

from test_qt_new_transcription import dialog, rows, until
from test_qt_queue import page as queue_page
from test_qt_shell import qt_app, window_factory


def record(n, status="sucesso", **extra):
    from database import add_history, add_video
    video = add_video(f"https://www.youtube.com/watch?v=hist{n:07}", title=f"Aula {n}")
    add_history(video, status, **extra)


@pytest.fixture
def page(queue_page):
    page = queue_page.window_.navigate("history")
    until(lambda: page._loading is None)
    return page


def loaded(page, count):
    page.resync()
    until(lambda: page.model.total == count and page._loading is None)


def choose(page, n=0):
    row = page.model.rows[n]
    page.list.select([row.id], row.id)
    until(lambda: page._checked and page._checked[0] == row.id)
    return row


def test_every_record_is_reachable_and_search_is_complete(page):
    for n in range(230):
        record(n, *(["erro_download"] if n == 3 else []), **({"error_message": "Sem acesso"} if n == 3 else {}))
    loaded(page, 230)
    assert len(page.model.rows) in (100, 200) and page.summary.text() == "230 registros"
    bar = page.list.verticalScrollBar()

    def down():
        bar.setValue(bar.maximum())
        return len(page.model.rows) == 230

    until(down)
    assert len({row.id for row in page.model.rows}) == 230
    page.search.setText("Sem acesso")
    until(lambda: page.model.total == 1)
    row = page.model.rows[0]
    assert (row.title, row.state, row.detail) == ("Aula 3", "Falhou", "Sem acesso")
    page.search.setText("inexistente")
    until(lambda: page.empty.isVisible())
    assert "inexistente" in page.empty.text()


def test_new_record_keeps_selection(page):
    for n in range(3):
        record(n)
    loaded(page, 3)
    chosen = choose(page, 1)
    record(9)
    loaded(page, 4)
    assert page.list.selected() == [chosen] and page.model.rows[0].title == "Aula 9"


@pytest.mark.parametrize("way", ["button", "enter", "double"])
def test_reprocess_puts_the_link_in_the_queue(page, way):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    record(1)
    loaded(page, 1)
    choose(page)
    if way == "button":
        page.again.click()
    elif way == "enter":
        page.list.setFocus()
        QTest.keyClick(page.list, Qt.Key.Key_Return)
    else:
        page.list.doubleClicked.emit(page.model.index(0))
    queue_page = page.window_.views["queue"]
    until(queue_page.isVisible)
    until(lambda: queue_page.list.selected())
    assert rows("SELECT input_value, status FROM jobs") == [
        ("https://www.youtube.com/watch?v=hist0000001", "draft")]


def test_reprocess_unavailable_explains_why(page, tmp_path):
    from database import add_history, add_video
    gone = tmp_path / "apagado.mp3"
    add_history(add_video(str(gone), title="Apagado"), "sucesso")
    loaded(page, 1)
    choose(page)
    assert not page.again.isEnabled() and page.reason.text()
    page.reprocess()
    until(lambda: page.notice.isVisible())
    assert rows("SELECT count(*) FROM jobs") == [(0,)]


def test_conversion_is_repeated_with_its_options(page, tmp_path, monkeypatch):
    from app import conversion
    from app.history import record_conversion_history
    source = tmp_path / "aula.mov"
    source.write_bytes(b"x")
    record_conversion_history(
        input_path=str(source), status="sucesso", output_file=str(tmp_path / "saida" / "aula.mp3"),
        details={"profile": "mp3", "target_container": "mp3", "uses_copy": False, "discarded_streams": [1]})
    asked = []
    monkeypatch.setattr(conversion, "enqueue_conversion", lambda path, **k: asked.append((path, k["options"])) or "x")
    loaded(page, 1)
    assert page.model.rows[0].state == "Convertida"
    choose(page)
    page.again.click()
    until(lambda: asked)
    path, options = asked[0]
    assert path == str(source) and options["output_dir"] == str(tmp_path / "saida")
    assert (options["profile"], options["allow_reencode"], options["confirm_discard_streams"],
            options["on_collision"]) == ("mp3", True, True, "rename")


def test_open_media_only_when_it_exists(page, tmp_path, monkeypatch, qt_app):
    from gui_qt.pages import history as module
    opened = []
    monkeypatch.setattr(module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    audio = tmp_path / "áudio #1.mp3"
    audio.write_bytes(b"x")
    record(1, audio_path=str(audio), video_path=str(tmp_path / "sumiu.mp4"))
    loaded(page, 1)
    choose(page)
    assert page.audio.isEnabled() and not page.video.isEnabled() and "não está mais" in page.video.toolTip()
    page.audio.click()
    assert opened == [str(audio)]
    page.copy_button.click()
    assert qt_app.clipboard().text().endswith("hist0000001")


def test_clear_erases_only_the_records(page, tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    record(1, audio_path=str(audio))
    record(2)
    loaded(page, 2)
    page.clear.click()
    assert "2 registros" in dialog(page, "Cancelar").text()
    assert page.model.total == 2
    page.clear.click()
    dialog(page, "Limpar")
    until(lambda: page.model.total == 0 and page.empty.isVisible())
    assert audio.exists() and rows("SELECT count(*) FROM videos") == [(2,)]
