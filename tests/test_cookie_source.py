"""Sessão do navegador: só o nome é gravado e o yt-dlp lê os cookies na hora."""

import json

import pytest

from app import cookie_source
from app.job_options import JobOptionsError, snapshot_global_options, validate_transcribe_options
from config import Config
from database import init_database, set_setting


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv("YT_TRANSCRIBER_DATA_DIR", str(tmp_path / "data"))
    Config._instance = None
    init_database()
    yield tmp_path
    Config._instance = None


def test_only_the_browser_name_is_frozen(base):
    cookies = base / "cookies_secretos.txt"
    cookies.write_text("SEGREDO")
    set_setting("cookies_path", str(cookies))
    frozen = snapshot_global_options({"cookie_source": "browser", "browser_name": "Firefox"})
    assert (frozen["cookie_source"], frozen["browser_name"], frozen["cookie_path"]) == ("browser", "firefox", None)
    assert "cookies_secretos" not in json.dumps(frozen)
    # De volta ao arquivo ou a nenhum, o nome do navegador sai.
    for source in ("file", "none"):
        changed = validate_transcribe_options({**frozen, "cookie_source": source, "cookie_path": str(cookies)})
        assert changed["browser_name"] is None


def test_browser_must_be_named_and_known():
    for options in ({"cookie_source": "browser"}, {"browser_name": "firefox"},
                    {"cookie_source": "browser", "browser_name": "netscape"}):
        with pytest.raises(JobOptionsError):
            validate_transcribe_options(options)
    from yt_dlp.cookies import SUPPORTED_BROWSERS
    assert set(cookie_source.BROWSERS) <= set(SUPPORTED_BROWSERS)


def test_only_installed_browsers_are_offered(tmp_path, monkeypatch):
    monkeypatch.setattr(cookie_source.sys, "platform", "linux")
    monkeypatch.setattr(cookie_source.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert cookie_source.available_browsers() == {}
    (tmp_path / ".mozilla/firefox").mkdir(parents=True)
    (tmp_path / "cfg/google-chrome").mkdir(parents=True)
    assert cookie_source.available_browsers() == {"firefox": "Firefox", "chrome": "Chrome"}


def test_every_download_path_uses_the_browser(base, monkeypatch):
    from core import download_process, downloader, streaming_downloader, url_resolver
    from core.worker import TranscriberWorker
    seen = []

    def fake(op, url, opts, **kwargs):
        seen.append(opts)
        raise download_process.DownloadSubprocessError("falha simulada")

    for module in (download_process, downloader, streaming_downloader):
        monkeypatch.setattr(module, "run_ytdlp_subprocess", fake)
    worker = TranscriberWorker(print, print, print)
    worker.contract_version = 2
    worker.job_options = snapshot_global_options({"cookie_source": "browser", "browser_name": "firefox"})
    reference = worker._get_current_config()["cookies_path"]
    assert reference == "browser:firefox"
    url = "https://exemplo.org/v"
    downloader.Downloader().download_audio(url, base, cookies_path=reference)
    downloader.Downloader().download_video(url, base, cookies_path=reference)
    streaming_downloader.StreamingDownloader()._get_video_info(url, reference)
    url_resolver.expand_playlist_entries(url, cookies_path=reference)
    url_resolver.expand_generic_entries(url, cookies_path=reference)
    assert len(seen) == 5
    for opts in seen:
        assert opts["cookiesfrombrowser"] == ["firefox"] and "cookiefile" not in opts


def test_lookup_reads_the_cookie_file_without_rewriting_it(base):
    """Há até quatro consultas por vez e elas podem ser canceladas: o arquivo do usuário fica como está."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from core.download_process import run_ytdlp_subprocess
    received = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.headers.get("Cookie"))
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Set-Cookie", "novo=1; Max-Age=3600")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cookies = base / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n# anotação do usuário\n"
                       "127.0.0.1\tFALSE\t/\tFALSE\t4102444800\tsessao\tabc\n")
    before = cookies.read_bytes()
    try:
        run_ytdlp_subprocess("extract_info", f"http://127.0.0.1:{server.server_port}/v.mp4",
                             {"extract_flat": "in_playlist", "quiet": True, "cookiefile": str(cookies)},
                             download=False, timeout_seconds=60)
    finally:
        server.shutdown()
        server.server_close()
    assert received and "sessao=abc" in received[0]
    assert cookies.read_bytes() == before
