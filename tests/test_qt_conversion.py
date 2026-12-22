"""Tela Converter mídia: FFmpeg, banco e executor reais em pasta isolada."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from test_qt_new_transcription import dialog, rows, until
from test_qt_queue import Hold, click
from test_qt_shell import qt_app, window_factory

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requer FFmpeg")
VIDEO = ("-f", "lavfi", "-i", "testsrc=d=1:s=160x120:r=10")
SOUND = ("-f", "lavfi", "-i", "sine=d=1")
H264 = ("-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac")


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    folder = tmp_path_factory.mktemp("midia")
    (folder / "s.srt").write_text("1\n00:00:00,000 --> 00:00:00,900\nolá\n", encoding="utf-8")

    def make(name, *args):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args, str(folder / name)], check=True)

    make("aula.mp4", *VIDEO, *SOUND, *H264)
    make("legenda.mkv", *VIDEO, *SOUND, "-i", str(folder / "s.srt"), "-map", "0", "-map", "1", "-map", "2", *H264)
    make("som.mp3", *SOUND)
    (folder / "ruim.mp4").write_bytes(b"nada")
    return folder


@pytest.fixture
def page(window_factory, monkeypatch, qt_app, tmp_path):
    from app import jobs, queue as queue_service
    from config import Config
    from database import init_database
    from gui_qt.navigation import PAGES
    from gui_qt.pages import convert as module, new_transcription, queue

    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    # window_factory troca o executor por um falso em app.jobs; aqui ele é o de verdade.
    monkeypatch.setattr(jobs, "start_worker_loop", queue_service.start_worker_loop)
    monkeypatch.setattr(module, "POLL_MS", 30)
    for target in (queue, new_transcription):
        monkeypatch.setattr(target, "ACTIVE_MS", 30)
        monkeypatch.setattr(target, "IDLE_MS", 60)
    monkeypatch.setattr(new_transcription, "available_browsers", lambda: {})
    Config._instance = None
    win = window_factory(PAGES, wait=False)
    init_database()
    until(win.isVisible)
    page = win.navigate("convert")
    until(lambda: page._folder and not page._studying)
    page.set_folder(str(Config().data_dir / "saida"))
    yield page
    jobs.stop_worker_loop(timeout=5)
    monkeypatch.setattr(jobs, "has_active_work", lambda: False)
    win.close()
    until(lambda: win._finished)
    jobs.set_process_function(None)
    Config._instance = None


def add(page, *paths, profile="mp4"):
    size = len(page.items)
    page.add_files(paths)
    until(lambda: len(page.items) > size)
    page.format.setCurrentIndex(page.format.findData(profile))
    settle(page)


def settle(page):
    until(lambda: not page._studying and not page._typing.isActive())


def select(page, *numbers):
    page.list.select([page.items[n].id for n in numbers], page.items[numbers[-1]].id)


def states(page):
    return [row.state for row in page.model.rows]


def finish(page):
    until(lambda: not page._sending)
    assert any(item.job for item in page.items), [row.detail for row in page.model.rows]
    until(lambda: not any(item.live for item in page.items), 20)


def output(page):
    return sorted(path.name for path in Path(page._folder).iterdir())


# Um arquivo


def test_one_file_shows_the_name_before_and_the_result_after(page, media):
    add(page, media / "aula.mp4", profile="mkv")
    assert "Vai criar aula.mkv · sem recodificar" in page.model.rows[0].detail and states(page) == ["Pronto"]
    assert not Path(page._folder).exists() and rows("SELECT COUNT(*) FROM jobs") == [(0,)]
    original = (media / "aula.mp4").read_bytes()
    click(page.start)
    finish(page)
    assert states(page) == ["Convertida"] and "Criou aula.mkv" in page.model.rows[0].detail
    assert output(page) == ["aula.mkv"] and (media / "aula.mp4").read_bytes() == original
    assert rows("SELECT operation, status FROM history") == [("convert", "sucesso")]
    assert rows("SELECT (SELECT COUNT(*) FROM videos), (SELECT COUNT(*) FROM transcriptions)") == [(0, 0)]


def test_chosen_name_and_taken_name_are_shown_and_respected(page, media):
    from PySide6.QtTest import QTest
    folder = Path(page._folder)
    folder.mkdir()
    (folder / "minha aula.mkv").write_bytes(b"alheio")
    add(page, media / "aula.mp4", profile="mkv")
    QTest.keyClicks(page.name, "minha aula")
    assert not page.start.isEnabled()  # o nome mostrado ainda é o anterior
    settle(page)
    assert "minha aula (1).mkv" in page.model.rows[0].detail
    page.collision.setCurrentIndex(page.collision.findData("fail"))
    settle(page)
    assert states(page) == ["Não converte"] and "Já existe" in page.about.text() and not page.start.isEnabled()
    page.collision.setCurrentIndex(0)
    settle(page)
    click(page.start)
    finish(page)
    assert output(page) == ["minha aula (1).mkv", "minha aula.mkv"]
    assert (folder / "minha aula.mkv").read_bytes() == b"alheio"


def test_reencoding_and_container_only_are_choices(page, media):
    add(page, media / "aula.mp4", profile="webm")
    assert "recodifica" in page.model.rows[0].detail and page.start.isEnabled()
    page.reencode.setChecked(False)
    settle(page)
    assert states(page) == ["Não converte"] and "exige recodificar" in page.about.text()
    page.format.setCurrentIndex(page.format.findData("remux"))
    page.container.setCurrentIndex(page.container.findData("webm"))
    settle(page)
    assert states(page) == ["Não converte"] and "h264" in page.about.text() and page.reencode.isHidden()
    page.container.setCurrentIndex(page.container.findData("mov"))
    settle(page)
    click(page.start)
    finish(page)
    assert output(page) == ["aula.mov"]


def test_audio_starts_as_mp3_but_keeps_an_audio_choice(page, media):
    page.add_files([media / "som.mp3"])
    until(lambda: page.items)
    settle(page)
    assert page.format.currentData() == "mp3" and page.items[0].ready
    page.clear.click()
    page.format.setCurrentIndex(page.format.findData("wav"))
    page.add_files([media / "som.mp3"])
    until(lambda: page.items)
    assert page.format.currentData() == "wav"


def test_folder_follows_the_settings_until_one_is_chosen(page, tmp_path):
    from database import set_setting
    chosen = page._folder
    set_setting("output_dir", str(tmp_path / "nova"))
    page.window_.navigate("library")
    page.window_.navigate("convert")
    settle(page)
    assert page._folder == chosen
    page._own_folder = False
    page.window_.navigate("library")
    page.window_.navigate("convert")
    until(lambda: page.folder.text() == str(tmp_path / "nova"))


# Vários


def test_batch_with_equal_names_and_one_refused(page, media, tmp_path):
    other = tmp_path / "outra"
    other.mkdir()
    shutil.copy(media / "aula.mp4", other)
    add(page, media / "aula.mp4", other / "aula.mp4", media / "som.mp3", media / "ruim.mp4", profile="mkv")
    assert states(page) == ["Pronto", "Pronto", "Não converte", "Não converte"]
    details = [row.detail for row in page.model.rows]
    assert "aula.mkv" in details[0] and "aula (1).mkv" in details[1]
    assert "não possui faixa de vídeo" in details[2] and "danificado" in details[3]
    assert page.start.text() == "Converter 2 arquivos"
    click(page.start)
    finish(page)
    assert states(page) == ["Convertida", "Convertida", "Não converte", "Não converte"]
    assert output(page) == ["aula (1).mkv", "aula.mkv"]
    assert rows("SELECT COUNT(*), COUNT(DISTINCT batch_id) FROM jobs") == [(2, 1)]
    page.clear.click()
    assert not page.items and output(page) == ["aula (1).mkv", "aula.mkv"]


def test_files_that_do_not_enter_say_why(page, media, tmp_path):
    page.add_files([media / "aula.mp4", tmp_path, tmp_path / "nada.mp4", "https://example.org/v", media / "s.srt"])
    until(lambda: page.items)
    text = page.notice.text()
    assert len(page.items) == 1 and "é uma pasta" in text and "não encontrado" in text and "é um link" in text
    page.add_files([media / "aula.mp4", media / "som.mp3"])
    until(lambda: len(page.items) == 2)  # o repetido não entra duas vezes


def test_dropping_files_adds_them(page, media):
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(media / name)) for name in ("aula.mp4", "som.mp3")])
    page.dropEvent(QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, data, Qt.MouseButton.LeftButton,
                              Qt.KeyboardModifier.NoModifier))
    until(lambda: len(page.items) == 2)


def test_lost_tracks_need_a_yes(page, media):
    add(page, media / "legenda.mkv", media / "aula.mp4", profile="webm")
    assert states(page) == ["Pronto, com aviso", "Pronto"] and "perde faixas: 1 de legenda" in page.model.rows[0].detail
    click(page.start)
    assert "legenda.mkv: 1 de legenda" in dialog(page).text()
    dialog(page, "Cancelar")
    assert rows("SELECT COUNT(*) FROM jobs") == [(0,)]
    click(page.start)
    dialog(page, "Só o outro")
    finish(page)
    assert output(page) == ["aula.webm"] and not page.items[0].job
    settle(page)
    click(page.start)
    dialog(page, "assim mesmo")
    finish(page)
    assert output(page) == ["aula.webm", "legenda.webm"]


# Espera, falha e cancelamento


def test_waits_behind_the_queue_and_says_for_what(page, media):
    from app import jobs, queue
    hold = Hold()
    jobs.set_process_function(hold)
    first, second = queue.add_items(["https://example.org/a", "https://example.org/b"], status="queued", auto_start=True)
    until(lambda: hold.started)
    add(page, media / "aula.mp4", media / "legenda.mkv", profile="mkv")
    click(page.start)
    until(lambda: states(page) == ["Aguardando a vez"] * 2)
    until(lambda: "https://example.org/a" in page.model.rows[0].detail)
    queue_page = page.window_.navigate("queue")
    until(lambda: len(queue_page.model.rows) >= 2)
    assert [row.title for row in queue_page.model.rows][-2:] == ["aula.mp4", "legenda.mkv"]
    page.window_.navigate("convert")
    hold.go.set()
    finish(page)
    assert hold.started == [first, second, *(item.job for item in page.items)]


def test_paused_queue_is_not_shown_as_waiting(page, media):
    from app import jobs, queue
    hold = Hold()
    jobs.set_process_function(hold)
    add(page, media / "aula.mp4", media / "legenda.mkv", profile="mkv")
    click(page.start)
    until(lambda: hold.started and states(page)[0].startswith("Convertendo"))
    queue.pause_queue()
    until(lambda: states(page)[1] == "Pausada")
    queue.resume_queue()
    until(lambda: states(page)[1] == "Aguardando a vez")
    select(page, 1)
    click(page.cancel)
    until(lambda: states(page)[1] == "Cancelada")
    select(page, 0)
    click(page.cancel)
    until(lambda: states(page)[0] == "Cancelada")


def test_failure_of_one_does_not_stop_the_other_and_can_be_repeated(page, media, tmp_path):
    from app import jobs
    gone = tmp_path / "some.mp4"
    shutil.copy(media / "aula.mp4", gone)
    kept = gone.read_bytes()

    def lose_first(job):  # o arquivo some entre o envio e a execução
        if job.input_value == str(gone):
            gone.unlink()
        return jobs.REGISTERED_EXECUTORS["convert", 2](job)

    jobs.set_process_function(lose_first)
    add(page, gone, media / "aula.mp4", profile="mkv")
    click(page.start)
    finish(page)
    jobs.set_process_function(None)
    assert states(page) == ["Falhou", "Convertida"] and "não encontrado" in page.model.rows[0].detail
    gone.write_bytes(kept)
    select(page, 0)
    click(page.again)
    until(lambda: page.items[0].ready)
    assert rows("SELECT COUNT(*) FROM jobs WHERE status='failed'") == [(0,)]
    settle(page)
    click(page.start)
    finish(page)
    assert states(page) == ["Convertida"] * 2 and output(page) == ["aula.mkv", "some.mkv"]


def test_file_gone_before_sending_and_refused_folder(page, media, tmp_path):
    gone = tmp_path / "some.mp4"
    shutil.copy(media / "aula.mp4", gone)
    add(page, gone, media / "aula.mp4", profile="mkv")
    gone.unlink()
    click(page.start)
    finish(page)
    assert states(page) == ["Não converte", "Convertida"] and "não está mais" in page.model.rows[0].detail
    page.clear.click()
    add(page, media / "aula.mp4", profile="mkv")
    page.set_folder(str(tmp_path.parent.parent / "fora"))  # fora da pasta isolada
    settle(page)
    click(page.start)
    until(lambda: states(page) == ["Não converte"])
    assert "1 arquivo não entrou na fila" in page.notice.text() and "recusada" in page.model.rows[0].detail


# Resultado


def test_result_is_transcribed_only_by_choice(page, media):
    add(page, media / "aula.mp4", profile="mp3")
    click(page.start)
    finish(page)
    created = Path(page._folder) / "aula.mp3"
    assert rows("SELECT kind FROM jobs") == [("convert",)]
    select(page, 0)
    click(page.result)
    until(lambda: "queue" in page.window_.views)
    queue_page = page.window_.views["queue"]
    until(lambda: queue_page.isVisible() and queue_page.list.selected())
    assert rows("SELECT input_value, status FROM jobs WHERE kind='transcribe'") == [(str(created), "draft")]
    page.window_.navigate("convert")
    created.unlink()
    page.result.click()
    until(lambda: "não está mais" in page.notice.text())
    assert rows("SELECT COUNT(*) FROM jobs") == [(2,)]


def test_history_repeats_a_conversion_and_transcribes_its_result(page, media):
    add(page, media / "aula.mp4", profile="mp3")
    click(page.start)
    finish(page)
    history = page.window_.navigate("history")
    until(lambda: history.model.rows)
    history.list.select([history.model.rows[0].id], history.model.rows[0].id)
    click(history.again)
    until(page.isVisible)
    finish(page)
    until(lambda: states(page) == ["Convertida"] * 2)
    assert output(page) == ["aula (1).mp3", "aula.mp3"]
    page.window_.navigate("history")
    until(lambda: len(history.model.rows) == 2)
    history.list.select([history.model.rows[0].id], history.model.rows[0].id)
    assert history.audio.isHidden() and history.video.isHidden()
    click(history.result)
    until(lambda: rows("SELECT input_value, status FROM jobs WHERE kind='transcribe'") == [
        (str(Path(page._folder) / "aula (1).mp3"), "draft")])


def test_everything_fits_at_the_smallest_size(page, media):
    from PySide6.QtWidgets import QPushButton
    page.window_.resize(1000, 650)
    add(page, media / "aula.mp4", profile="remux")
    until(lambda: page.scroll.widget().width() <= page.scroll.viewport().width())
    for button in page.findChildren(QPushButton):
        if button.isVisible():
            right = button.mapTo(page, button.rect().topRight()).x()
            assert right < page.width() and button.width() >= button.sizeHint().width(), button.text()
