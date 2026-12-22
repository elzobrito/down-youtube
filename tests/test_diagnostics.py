"""Diagnóstico dos programas: serviço, cartão das Configurações e escolha por item."""

import json
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import devices, diagnostics, jobs
from test_device_selection import iso_opts, sound, whisper

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requer FFmpeg")


@pytest.fixture
def ollama():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = {"/api/version": {"version": "9.9"}, "/api/tags": {"models": [{"name": "conversa:latest"}]}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body[self.path]).encode())

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    server.server_close()


def script(folder, name, body):
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def by_name(values, **more):
    return {found.name: found for found in diagnostics.check(values, **more)}


def test_everything_found_with_path_and_version(iso_opts, whisper, ollama, tmp_path):
    ffmpeg = script(tmp_path, "ffmpeg", "print('ffmpeg version 8.1 Copyright')")
    probe = script(tmp_path, "ffprobe", "print('ffprobe version 8.1 Copyright')")
    memory = script(tmp_path, "rag", "")
    model = tmp_path / "ggml.bin"
    model.write_bytes(b"lmgg" + bytes(2 * 1024 ** 2))
    seen = []
    found = by_name({
        "ffmpeg_path": ffmpeg, "whisper_cli": whisper(1), "whisper_model": str(model), "whisper_vad_model": str(model),
        "whisper_vad_enabled": True, "ollama_url": ollama, "ollama_model": "conversa",
        "transcript_improvement_model": "", "rag_sqlite_cli": memory}, publish=seen.append)
    assert seen == list(found.values())
    assert {c.state for c in seen} == {"ok"}, seen
    assert (found["FFmpeg"].version, found["FFmpeg"].path) == ("8.1", ffmpeg)
    assert (found["FFprobe"].version, found["FFprobe"].path) == ("8.1", probe)
    assert found["Modelo do Whisper"].version == "2 MB" and found["Modelo do Whisper"].path == str(model)
    assert found["Placa de vídeo"].version == "NVIDIA Placa 0 (4 GB)"
    assert found["Ollama"].version == "9.9" and found["yt-dlp"].version
    assert str(iso_opts[1]) in found["Aplicativo"].detail  # os dados realmente abertos


def test_each_problem_is_told_apart(iso_opts, whisper, ollama, tmp_path):
    model = tmp_path / "ggml.bin"
    model.write_text("isto não é um modelo")
    found = by_name({
        "ffmpeg_path": script(tmp_path, "ffmpeg", "import sys; sys.exit('biblioteca ausente')"),
        "whisper_cli": "/nao/existe", "whisper_model": str(model), "ollama_url": ollama,
        "ollama_model": "outro", "transcript_improvement_model": "conversa", "rag_sqlite_cli": ""})
    assert found["FFmpeg"].state == "problem" and "biblioteca ausente" in found["FFmpeg"].detail
    assert found["Whisper"].state == "missing" and found["Whisper"].path == "/nao/existe"
    assert found["Modelo do Whisper"].state == "problem"
    assert found["Placa de vídeo"].optional and found["Placa de vídeo"].state == "missing"
    assert found["Ollama"].state == "problem" and "outro" in found["Ollama"].detail
    assert "conversa" not in found["Ollama"].detail
    assert by_name({"ollama_url": "http://127.0.0.1:1"})["Ollama"].state == "missing"


def test_program_that_hangs_is_stopped(tmp_path):
    slow = script(tmp_path, "lento", "import time; time.sleep(60)")
    start = time.monotonic()
    with pytest.raises(devices.ToolError, match="Não respondeu"):
        devices.run_tool([slow], timeout=0.5)
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    with pytest.raises(devices.ToolError, match="Interrompido"):
        devices.run_tool([slow], stop)
    assert time.monotonic() - start < 8


@needs_ffmpeg
def test_conversion_does_not_need_whisper_or_ollama(iso_opts, tmp_path):
    from app import conversion
    from database import set_setting

    for key, value in {"whisper_cli": "/nao/existe", "whisper_model": "/nao/existe.bin",
                       "ollama_url": "http://127.0.0.1:1", "rag_sqlite_cli": "/nao/existe", "notifications_enabled": "0",
                       "ffmpeg_path": shutil.which("ffmpeg")}.items():
        set_setting(key, value)
    source = tmp_path / "som.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=1", str(source)], check=True)
    job = conversion.enqueue_conversion(str(source), options={"profile": "mp3", "allow_reencode": True, "output_dir": str(iso_opts[1] / "saida")})
    jobs.start_worker_loop()
    done = jobs.wait_job(job, timeout=40)
    assert done.status == "done", done.error_message
    assert (iso_opts[1] / "saida" / "som.mp3").stat().st_size


# Tela

try:
    from test_qt_settings import page
    from test_qt_shell import qt_app, until, window_factory
except pytest.skip.Exception:  # sem PySide6, o serviço continua testado
    @pytest.fixture
    def page():
        pytest.skip("requer PySide6")

    window_factory = page


def test_card_tests_what_is_typed_before_saving(page, whisper, monkeypatch, tmp_path):
    card = page.diagnostics
    page.fields["ffmpeg_path"].setText("/ainda/nao/salvo")
    page.fields["whisper_cli"].setText(whisper(1))
    page.fields["ollama_url"].setText("http://127.0.0.1:1")
    card.test_programs.click()
    assert not card.test_programs.isEnabled() and not card.test_device.isEnabled()
    until(card.test_programs.isEnabled, 20)
    found = {row.name: row for row in card.rows}
    assert found["FFmpeg"].path == "/ainda/nao/salvo" and found["Whisper"].state == "ok"
    assert "FFmpeg" in card.notice.text() and "Whisper" not in card.notice.text().replace("Modelo do Whisper", "")
    assert "Ollama" not in card.notice.text()  # opcional não vira alarme
    lines = len(card.rows)
    card.test_programs.click()
    until(card.test_programs.isEnabled, 20)
    assert len(card.rows) == lines and card.grid.count() == 3 * lines


def test_card_shows_what_was_used_apart_from_the_preference(page, whisper, tmp_path):
    from database import update_job_fields

    card = page.diagnostics
    until(lambda: "nenhuma transcrição" in card.device.text())
    page.fields["whisper_use_gpu"].setChecked(True)
    job = jobs.create_job(path=str(tmp_path / "fala.wav"), options={"device": "auto"}, auto_start=False)
    stages = {"transcription": {"backend": "CPU"}, "nerd_transcription": {"gpu_problem": "faltou memória na placa de vídeo"}}
    update_job_fields(job, status="done", progress_json=json.dumps({"by_stage": stages}), finished_at="2026-12-21T20:00:00")
    card.refresh()
    until(lambda: "Processador" in card.device.text())
    assert "Preferência: placa de vídeo, se houver." in card.device.text()
    assert "faltou memória" in card.device.text() and "21/12/2026 20:00" in card.device.text()
    model = tmp_path / "m.bin"
    model.write_bytes(b"lmgg")
    page.fields["whisper_model"].setText(str(model))
    page.fields["whisper_cli"].setText(whisper(1))
    card.test_device.click()
    until(card.test_device.isEnabled, 20)
    assert "Placa de vídeo (CUDA0)" in card.notice.text()
    whisper(0)
    card.test_device.click()
    until(card.test_device.isEnabled, 20)
    assert "Processador" in card.notice.text() and "CUDA não iniciou" in card.notice.text()
    assert card.notice.property("level") == "error"


def test_item_can_choose_the_device(window_factory, iso_opts, whisper, monkeypatch):
    from app import settings
    from gui_qt.navigation import PAGES
    from gui_qt.pages import new_transcription

    monkeypatch.setattr(new_transcription, "available_browsers", lambda: {})
    cli = whisper(1)
    monkeypatch.setattr(settings, "get_all_settings", lambda: {"whisper_cli": cli})
    win = window_factory(PAGES)
    page = win.views["new_transcription"]
    until(lambda: page.device.findData("gpu:0") > 0)
    assert "device" not in page.options()  # sem escolha, valem as configurações
    page.device.setCurrentIndex(page.device.findData("cpu"))
    assert page.options()["device"] == "cpu" and page.options()["device_required"] is False
    page.device.setCurrentIndex(page.device.findData("gpu:0"))
    assert page.options()["device"] == "gpu:0" and page.options()["device_required"] is True
    win.resize(win.minimumSize())
    page.keep_video.setChecked(True)
    page.text_source.setCurrentIndex(1)
    until(lambda: win.width() == win.minimumWidth())
    body, view = page.scroll.widget(), page.scroll.viewport()
    until(lambda: body.width() <= view.width())
    win.close()
    until(lambda: win._finished)
