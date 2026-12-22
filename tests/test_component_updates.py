"""Atualização do yt-dlp: consulta separada, origem e integridade conferidas, falha preserva a versão anterior."""

import hashlib
import io
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import components, diagnostics
from core import download_process
from test_job_options import iso_opts

try:
    from test_qt_settings import page
    from test_qt_shell import qt_app, until, window_factory
except pytest.skip.Exception:  # sem PySide6: só o serviço
    @pytest.fixture
    def page():
        pytest.skip("requer PySide6")

NEW, NEWER = "2090.1.2", "2090.2.3"  # como o PyPI escreve
ROOT = Path(__file__).resolve().parents[1]


def package(version, init=""):
    """Um yt-dlp de mentira com o que o aplicativo usa dele."""
    padded = ".".join(part.zfill(2) for part in version.split("."))
    files = {
        "yt_dlp/__init__.py": f"from . import version, utils\n{init}\nclass YoutubeDL:\n"
                              "    def __init__(self, options): pass\n    def close(self): pass\n",
        "yt_dlp/version.py": f"__version__ = '{padded}'\n",
        "yt_dlp/utils.py": "class DownloadError(Exception): pass\n",
        "yt_dlp/networking.py": "class Request: pass\n",
    }
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as out:
        for name, text in files.items():
            out.writestr(name, text)
    return data.getvalue()


@pytest.fixture
def site():
    """Servidor local: ``files`` por caminho; ``hold`` para no meio da resposta; ``cut`` derruba a conexão."""
    state = SimpleNamespace(files={}, asked=[], hold=None, cut=False, half=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.asked.append(self.path)
            body = state.files.get(self.path)
            if body is None:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                if state.hold or state.cut:
                    self.wfile.write(body[:len(body) // 2])
                    self.wfile.flush()
                    state.half.set()
                    if state.cut:
                        return
                    state.hold.wait(20)
                    body = body[len(body) // 2:]
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}/"
    yield state
    if state.hold:
        state.hold.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def pypi(iso_opts, site, monkeypatch):
    monkeypatch.setattr(components, "PYPI", site.url + "json")
    monkeypatch.setattr(components, "PYPI_FILES", site.url)

    def publish(version, body=None, **changes):
        body = package(version) if body is None else body
        name = f"yt_dlp-{version}-py3-none-any.whl"
        site.files["/" + name] = body
        wheel = {"packagetype": "bdist_wheel", "yanked": False, "url": site.url + name, "size": len(body),
                 "digests": {"sha256": hashlib.sha256(body).hexdigest()}, **changes}
        site.files["/json"] = json.dumps({"info": {"version": version}, "urls": [wheel]}).encode()

    site.publish = publish
    publish(NEW)
    return site


def folder():
    from config import Config
    return Path(Config().data_dir) / "components"


def used_by_downloads():
    """O yt-dlp que um processo de download realmente importa."""
    code = "import yt_dlp; print(yt_dlp.version.__version__)"
    run = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=download_process._build_subprocess_env(),
                         capture_output=True, text=True, check=True)
    return components.version_numbers(run.stdout)


def test_looking_up_installs_nothing(pypi):
    before = components.ytdlp_version()
    found = components.look_up()
    assert (found["version"], found["current"], found["newer"]) == (NEW, before, True)
    assert pypi.asked == ["/json"] and not folder().exists()
    assert components.ytdlp_version() == before
    pypi.publish("2001.1.1")
    assert components.look_up()["newer"] is False


def test_updated_version_is_the_one_downloads_use_and_can_be_undone(pypi):
    bundled = components.ytdlp_version()
    said = []
    assert components.update_ytdlp(components.look_up(), publish=said.append) == NEW
    assert used_by_downloads() == (2090, 1, 2) and any("%" in text for text in said)
    row = diagnostics._ytdlp({}, None)
    assert row.version == NEW and row.path.startswith(str(folder())) and row.state == "ok"
    assert components.look_up()["newer"] is False
    pypi.publish(NEWER)
    components.update_ytdlp(components.look_up())
    assert used_by_downloads() == (2090, 2, 3)
    assert components.restore_ytdlp() == NEW and used_by_downloads() == (2090, 1, 2)
    assert components.restore_ytdlp() == bundled and used_by_downloads() == components.version_numbers(bundled)


def test_technical_details_show_the_version_in_use(pypi, tmp_path, monkeypatch):
    from core import streaming_downloader

    components.update_ytdlp(components.look_up())
    monkeypatch.setattr(streaming_downloader, "start_streaming_ytdlp_subprocess", lambda *_, **__: None)
    seen = []
    pipeline = streaming_downloader.StreamingDownloader(progress_callback=seen.append)
    monkeypatch.setattr(pipeline, "_get_video_info", lambda *_: {"id": "x", "title": "x"})
    pipeline.download_and_convert_streaming("http://127.0.0.1/x", str(tmp_path / "saida"), ffmpeg_path=sys.executable)
    assert [step["ytdlp_version"] for step in seen if step["stage"] == "nerd_download"] == [NEW]


BROKEN = {
    "outro conteúdo": dict(digests={"sha256": "0" * 64}),
    "maior que o anunciado": dict(size=10),
    "incompleto": dict(size=10 ** 6),
    "não é um pacote": dict(body=b"nada disso" * 50),
    "outra versão": dict(body=package("2090.9.9")),
    "não abre": dict(body=package(NEWER, "raise ImportError('Python antigo demais')")),
    "sem o que o aplicativo usa": dict(body=package(NEWER, "del utils.DownloadError")),
}


@pytest.mark.parametrize("case", BROKEN)
def test_bad_release_keeps_the_previous_version(pypi, case):
    components.update_ytdlp(components.look_up())
    before = sorted(item.name for item in folder().iterdir())
    pypi.publish(NEWER, **BROKEN[case])
    with pytest.raises(components.ComponentError):
        components.update_ytdlp(components.look_up())
    assert components.ytdlp_version() == NEW and used_by_downloads() == (2090, 1, 2)
    assert sorted(item.name for item in folder().iterdir()) == before


def test_lost_connection_and_stop_keep_the_previous_version(pypi):
    components.update_ytdlp(components.look_up())
    before = sorted(item.name for item in folder().iterdir())
    pypi.publish(NEWER)
    release = components.look_up()
    pypi.cut = True
    with pytest.raises(components.ComponentError):
        components.update_ytdlp(release)
    pypi.cut, pypi.hold = False, threading.Event()
    pypi.half.clear()
    stop = threading.Event()
    threading.Thread(target=lambda: (pypi.half.wait(10), stop.set()), daemon=True).start()
    started = time.monotonic()
    with pytest.raises(components.Stopped):
        components.update_ytdlp(release, stop)
    assert time.monotonic() - started < 5  # não espera a conexão parada
    assert components.ytdlp_version() == NEW and used_by_downloads() == (2090, 1, 2)
    assert sorted(item.name for item in folder().iterdir()) == before


@pytest.mark.skipif(os.name == "nt", reason="usa SIGKILL")
@pytest.mark.parametrize("moment", ["baixando", "ativando"])
def test_killed_update_keeps_the_previous_version(pypi, moment):
    components.update_ytdlp(components.look_up())
    pypi.publish(NEWER)
    release = components.look_up()
    if moment == "baixando":
        pypi.hold = threading.Event()
        pypi.half.clear()
    code = textwrap.dedent(f"""
        import os, signal, sys
        from app import components
        if {moment == "ativando"}:
            os.replace = lambda *_: os.kill(os.getpid(), signal.SIGKILL)
        components.update_ytdlp({release!r})
    """)
    child = subprocess.Popen([sys.executable, "-B", "-c", code], cwd=ROOT)
    if moment == "baixando":
        assert pypi.half.wait(20)
        child.kill()
    assert child.wait(60) == -9
    assert components.ytdlp_version() == NEW and used_by_downloads() == (2090, 1, 2)
    if pypi.hold:
        pypi.hold.set()
        pypi.hold = None
    # O que sobrou some depois de um dia, sem levar a versão em uso nem a anterior.
    for item in folder().iterdir():
        os.utime(item, (1, 1))
    assert components.update_ytdlp(release) == NEWER
    assert len([item for item in folder().iterdir() if item.is_dir()]) == 2
    assert not [item for item in folder().iterdir() if item.name.startswith(components.PARTIAL)]
    assert components.restore_ytdlp() == NEW


def test_version_in_use_survives_the_cleaning_of_the_next_download(pypi):
    components.update_ytdlp(components.look_up())
    for item in folder().iterdir():
        os.utime(item, (1, 1))
    pypi.publish(NEWER, digests={"sha256": "0" * 64})
    with pytest.raises(components.ComponentError):
        components.update_ytdlp(components.look_up())
    assert used_by_downloads() == (2090, 1, 2)


def test_unknown_origin_and_lack_of_space_are_refused_before_downloading(pypi, monkeypatch):
    pypi.publish(NEW, url="http://outro.lugar/yt_dlp.whl")
    with pytest.raises(components.ComponentError, match="origem desconhecida"):
        components.look_up()
    pypi.publish(NEW)
    release = components.look_up()
    pypi.asked.clear()
    monkeypatch.setattr(components.shutil, "disk_usage", lambda _: SimpleNamespace(free=components.SPARE))
    with pytest.raises(components.ComponentError, match="Falta espaço"):
        components.update_ytdlp(release)
    assert pypi.asked == []


def test_newer_bundled_version_wins_and_damaged_record_is_ignored(pypi, monkeypatch):
    components.update_ytdlp(components.look_up())
    monkeypatch.setattr(download_process, "bundled_ytdlp", lambda: "2091.01.01")
    assert components.ytdlp_dir() is None and components.ytdlp_version() == "2091.01.01"
    monkeypatch.undo()
    assert download_process.bundled_ytdlp() != "2091.01.01"


@pytest.mark.parametrize("text", ["", "{", "[]", '{"version": "2099.1.1", "folder": "../fora"}',
                                  '{"version": "2099.1.1", "folder": "yt-dlp-sumiu"}', '{"version": 3}'])
def test_damaged_record_falls_back_to_the_bundled_version(pypi, text):
    folder().mkdir(parents=True)
    (folder() / "yt-dlp.json").write_text(text)
    assert components.ytdlp_dir() is None and components.ytdlp_version() == download_process.bundled_ytdlp()


def test_every_outside_program_says_how_to_update_it():
    for name in ("yt-dlp", "FFmpeg", "FFprobe", "Whisper", "Modelo do Whisper", "Ollama", "Memória (rag-sqlite)"):
        assert components.how_to_update(name), name


def test_card_only_uses_the_network_after_each_click(pypi, page):
    card = page.diagnostics
    until(lambda: card.device.text())
    card.test_programs.click()
    until(card.test_programs.isEnabled, 20)
    assert pypi.asked == [] and card.update_button.isHidden() and card.restore.isHidden()
    ways = [card.grid.itemAt(i).widget().text() for i in range(2, card.grid.count(), 3)]
    assert sum("Para atualizar:" in way for way in ways) >= 6
    card.search.click()
    until(card.search.isEnabled)
    assert pypi.asked == ["/json"] and NEW in card.notice.text() and not card.update_button.isHidden()
    assert not folder().exists()
    card.update_button.click()
    until(card.search.isEnabled, 30)
    assert card.notice.property("level") == "success" and components.ytdlp_version() == NEW
    until(lambda: not card.restore.isHidden())
    assert card.update_button.isHidden()
    card.restore.click()
    until(lambda: card.restore.isHidden())
    assert components.ytdlp_dir() is None


def test_stop_button_keeps_everything_as_it_was(pypi, page):
    card = page.diagnostics
    card.search.click()
    until(card.search.isEnabled)
    pypi.hold = threading.Event()
    pypi.half.clear()
    card.update_button.click()
    until(pypi.half.is_set)
    assert not card.stop.isHidden() and not card.search.isEnabled()
    card.stop.click()
    until(card.search.isEnabled)
    assert "Nada foi alterado" in card.notice.text() and card.stop.isHidden()
    assert list(folder().iterdir()) == [] and components.ytdlp_dir() is None


def test_download_process_does_not_load_the_application():
    """O processo de download o importa de novo: com ``app`` haveria um ciclo, e na thread do download a importação
    dispara a coleta de memória, que ali aborta o Tkinter (Tcl_AsyncDelete)."""
    code = ("import sys, core.download_process as d, core.captions; d._build_subprocess_env(); "
            "print([name for name in sys.modules if name.split('.')[0] in ('app', 'database', 'tkinter')])")
    run = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert run.stdout.strip() == "[]"
