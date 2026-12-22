"""Capas: banco e cache isolados, servidor HTTP local e FFmpeg real. Nunca usa a internet."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
import shutil
import subprocess
import threading
import time

from PIL import Image
import pytest

from test_qt_library import execute, idle, insert, library_page
from test_qt_new_transcription import until
from test_qt_shell import qt_app, window_factory

RED, BLUE, GREEN = (200, 20, 20), (20, 20, 200), (20, 160, 20)


def picture(color, size=(1280, 720), kind="JPEG"):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, kind)
    return out.getvalue()


class Site:
    """`pages`: caminho -> bytes ou código de erro. `gate` segura as respostas."""

    def __init__(self):
        self.pages, self.asked, self.now, self.most = {}, [], 0, 0
        self.gate, self.lock = threading.Event(), threading.Lock()
        self.gate.set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                with outer.lock:
                    outer.asked.append(self.path)
                    outer.now += 1
                    outer.most = max(outer.most, outer.now)
                outer.gate.wait(20)
                body = outer.pages.get(self.path, 404)
                with outer.lock:
                    outer.now -= 1
                try:
                    self.send_response(body if isinstance(body, int) else 200)
                    self.end_headers()
                    if not isinstance(body, int):
                        self.wfile.write(body)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True).start()

    def close(self):
        self.gate.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site():
    server = Site()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    from app import covers
    monkeypatch.setattr(covers, "_blocked", {})
    monkeypatch.setattr(covers, "_offline_until", 0.0)
    monkeypatch.setattr(covers, "_total", None)


@pytest.fixture
def store(tmp_path, monkeypatch):
    from config import Config
    from database import init_database
    monkeypatch.setenv("YT_TRANSCRIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(Config, "_instance", None)
    init_database()
    return tmp_path


def video(number, thumbnail=None, path=None, duration=None):
    return ("INSERT INTO videos(id,url,title,thumbnail_url,video_path,duration) VALUES(?,?,?,?,?,?)",
            (number, f"https://example.org/{number}", f"Vídeo {number}", thumbnail, path and str(path), duration))


def colour(data):
    image = Image.open(io.BytesIO(data))
    return image.size, image.getpixel((image.width // 2, image.height // 2))


def near(found, wanted):
    return all(abs(a - b) < 40 for a, b in zip(found, wanted))


def clip(path, color, seconds=2):
    subprocess.run([shutil.which("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"color={color}:s=320x180:d={seconds}", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg ausente")


# Serviço


def test_remote_cover_is_shrunk_and_kept_on_disk(store, site):
    from app import covers
    site.pages["/a.webp"] = picture(RED, kind="WEBP")
    execute(video(1, site.url + "/a.webp"))
    cover = covers.load(1)
    size, pixel = colour(cover.data)
    assert size == covers.SIZE and near(pixel, RED) and len(cover.data) < 30_000
    assert covers.load(1) == cover and site.asked == ["/a.webp"]  # do disco
    assert covers.load(1, known=cover.key) == (cover.key, None)
    assert [path.suffix for path in covers.cache_dir().iterdir()] == [".jpg"]
    assert covers.cache_dir().is_relative_to(store / "data")


@pytest.mark.parametrize("size, wanted", [((640, 480), (480, 270)), ((300, 1200), (300, 270)), ((100, 60), (100, 60))])
def test_other_shapes_are_cropped_and_never_enlarged(store, site, size, wanted):
    from app import covers
    site.pages["/a"] = picture(RED, size)
    execute(video(1, site.url + "/a"))
    assert colour(covers.load(1).data)[0] == wanted


def test_missing_broken_and_huge_images_give_no_cover_and_are_not_repeated(store, site, monkeypatch):
    from app import covers
    monkeypatch.setattr(covers, "DOWNLOAD_LIMIT", 50_000)
    site.pages.update({"/b": b"<html>", "/c": b"x" * 50_001, "/d": 500})
    execute(*(video(n, f"{site.url}/{name}") for n, name in enumerate("abcd", 1)),
            video(5), video(6, "file:///etc/passwd"))
    for _ in range(2):
        assert [covers.load(n) for n in range(1, 8)] == [covers.NO_COVER] * 7
    assert sorted(site.asked) == ["/a", "/b", "/c", "/d"]


def test_old_large_youtube_image_falls_back_to_the_small_one(store, monkeypatch):
    import urllib.error
    from app import covers
    asked = []

    def get(url):
        asked.append(url)
        if "maxres" in url:
            raise urllib.error.HTTPError(url, 404, "", {}, None)
        return picture(GREEN, (320, 180))

    monkeypatch.setattr(covers, "_get", get)
    execute(video(1, "https://i.ytimg.com/vi_webp/abcdefghijk/maxresdefault.webp"))
    assert near(colour(covers.load(1).data)[1], GREEN)
    assert asked[1] == "https://i.ytimg.com/vi/abcdefghijk/mqdefault.jpg"


def test_without_network_uses_the_disk_and_does_not_insist(store, site, monkeypatch):
    from app import covers
    site.pages["/a"] = picture(RED)
    execute(video(1, site.url + "/a"), video(2, "http://127.0.0.1:9/b"), video(3, "http://127.0.0.1:9/c"))
    kept = covers.load(1)
    calls, real = [], covers._get
    monkeypatch.setattr(covers, "_get", lambda url: calls.append(url) or real(url))
    assert covers.load(2) == covers.load(3) == covers.NO_COVER
    assert len(calls) == 1 and covers.load(1) == kept
    monkeypatch.setattr(covers, "_offline_until", 0.0)  # a rede voltou
    execute(("UPDATE videos SET thumbnail_url=? WHERE id=2", (site.url + "/a",)))
    assert covers.load(2) == kept


def test_stopping_does_not_wait_for_the_network(store, site):
    from app import covers
    site.gate.clear()
    site.pages["/a"] = picture(RED)
    execute(video(1, site.url + "/a"))
    stop = threading.Event()
    threading.Timer(.3, stop.set).start()
    started = time.monotonic()
    assert covers.load(1, stopped=stop.is_set) == covers.NO_COVER
    assert time.monotonic() - started < 2 and not covers.cache_dir().exists()
    site.gate.set()
    assert covers.load(1).data  # parar não marca a capa como ruim


@ffmpeg
def test_local_frame_follows_the_file_and_waits_for_the_running_job(store):
    from app import covers
    path = clip(store / "aula -1 ação.mp4", "red")
    execute(video(1, "http://127.0.0.1:9/fora", path, 2))
    execute(("INSERT INTO jobs(id,status,input_type,input_value) VALUES('j','running','url','x')", ()))
    assert covers.load(1) == covers.NO_COVER
    execute(("UPDATE jobs SET status='done'", ()))
    first = covers.load(1)
    assert near(colour(first.data)[1], (254, 0, 0))
    clip(path, "blue")
    second = covers.load(1, known=first.key)
    assert second.key != first.key and near(colour(second.data)[1], (0, 0, 254))
    path.unlink()
    assert covers.load(1, known=second.key) == covers.NO_COVER


def test_job_started_during_remote_lookup_prevents_frame(store, site, monkeypatch):
    from app import covers
    path = store / "video.mp4"
    path.touch()
    execute(video(1, site.url + "/missing", path))
    get = covers._get

    def while_downloading(url):
        execute(("INSERT INTO jobs(id,status,input_type,input_value) VALUES('j','running','url','x')", ()))
        return get(url)  # 404

    monkeypatch.setattr(covers, "_get", while_downloading)
    monkeypatch.setattr(covers, "_frame", lambda *_: pytest.fail("FFmpeg com trabalho em execução"))
    assert covers.load(1) == covers.NO_COVER
    assert site.asked == ["/missing"]


def test_full_cache_drops_the_ones_used_longest_ago(store, site, monkeypatch):
    from app import covers
    for n in range(1, 11):
        site.pages[f"/{n}"] = picture((n * 20, 0, 0))
        execute(video(n, f"{site.url}/{n}"))
    keys = []
    for n in range(1, 10):
        keys.append(covers.load(n).key)
        os.utime(covers.cache_dir() / f"{keys[-1]}.jpg", (n, n))
    covers.load(1)  # usada agora: não é mais a mais antiga
    size = sum(path.stat().st_size for path in covers.cache_dir().iterdir())
    monkeypatch.setattr(covers, "DISK_LIMIT", size)
    covers.load(10)
    left = {path.stem for path in covers.cache_dir().iterdir()}
    assert keys[0] in left and keys[1] not in left and keys[8] in left
    assert sum(path.stat().st_size for path in covers.cache_dir().iterdir()) <= size


def test_unwritable_and_damaged_cache_still_shows_the_cover(store, site, monkeypatch):
    from app import covers
    site.pages["/a"] = picture(RED)
    execute(video(1, site.url + "/a"))
    path = covers.cache_dir() / f"{covers.load(1).key}.jpg"
    path.write_bytes(path.read_bytes()[:100])
    assert near(colour(covers.load(1).data)[1], RED) and len(site.asked) == 2
    shutil.rmtree(covers.cache_dir())
    covers.cache_dir().write_text("não é uma pasta")
    assert near(colour(covers.load(1).data)[1], RED)


# Biblioteca


def shown(page, tid, wait=True):
    """A cor do meio da capa do cartão, já sem nada em carga."""
    index = page.model.index(page.model.row(tid))
    page.view.scrollTo(index)
    page.view.viewport().grab()
    if wait:
        quiet(page.window(), page)
    cell = page.view.visualRect(index)
    image = page.view.viewport().grab().toImage()
    pixel = image.pixelColor(cell.x() + cell.width() // 2, cell.y() + 14)
    return pixel.red(), pixel.green(), pixel.blue()


def quiet(win, page):
    from gui_qt.models.covers import Covers
    covers = win.findChild(Covers)
    until(lambda: not page._loading and not covers._waiting and not covers._running and not covers._timer.isActive(), 60)
    return covers


def covered(count, site, colours=(RED, BLUE, GREEN)):
    def setup():
        for n in range(1, count + 1):
            site.pages[f"/{n}"] = picture(colours[n % len(colours)], (320, 180))
            execute(*insert(n, title=f"Aula {n:04}"),
                    ("UPDATE videos SET thumbnail_url=? WHERE id=?", (f"{site.url}/{n}", n)))
    return setup


def test_cards_show_their_own_cover_and_the_drawing_is_the_reserve(library_page, site):
    def setup():
        covered(5, site)()
        execute(("UPDATE videos SET thumbnail_url=NULL WHERE id=5", ()))

    site.gate.clear()
    win, page = library_page(setup=setup)
    page.view.viewport().grab()
    until(lambda: len(site.asked) == 2)
    drawing = shown(page, 4, wait=False)
    assert not any(near(drawing, c) for c in (RED, BLUE, GREEN))  # utilizável enquanto espera
    site.gate.set()
    quiet(win, page)
    for tid in range(1, 5):
        assert near(shown(page, tid), (RED, BLUE, GREEN)[tid % 3]), tid
    page.set_mode(False)
    assert near(page.view.viewport().grab().toImage().pixelColor(50, 98).getRgb(), (RED, BLUE, GREEN)[4 % 3])


def test_the_screen_comes_first_from_top_to_bottom(library_page, site, monkeypatch):
    from gui_qt.models import covers as model
    monkeypatch.setattr(model, "RUNNING", 1)
    site.gate.clear()
    win, page = library_page(setup=covered(40, site))
    page.view.viewport().grab()
    until(lambda: site.asked == ["/40"])
    # Duas pinturas antes da próxima passagem pelo temporizador da fila.
    page.view.viewport().grab()
    page.view.scrollTo(page.model.index(39))
    page.view.viewport().grab()
    row = min(row for row in range(40) if page.view.visualRect(page.model.index(row)).bottom() > 5)
    first = page.model.items[row]["id"]
    site.gate.set()
    quiet(win, page)
    assert site.asked[1:3] == [f"/{first}", f"/{first - 1}"]


def test_late_answer_never_goes_to_another_card(library_page, site):
    site.gate.clear()
    win, page = library_page(setup=covered(4, site))
    page.view.viewport().grab()
    until(lambda: len(site.asked) == 2)
    execute(("DELETE FROM transcriptions WHERE id=4", ()), *insert(9, title="Nova", date="2027-01-01 00:00:00"))
    page.resync()
    idle(page)
    site.gate.set()
    page.view.viewport().grab()
    quiet(win, page)
    assert [item["id"] for item in page.model.items][0] == 9
    assert not any(near(shown(page, 9), c) for c in (RED, BLUE, GREEN))
    for tid in (1, 2, 3):
        assert near(shown(page, tid), (RED, BLUE, GREEN)[tid % 3]), tid


def test_changed_address_appears_after_reloading_the_list(library_page, site):
    win, page = library_page(setup=covered(1, site))
    page.view.viewport().grab()
    quiet(win, page)
    assert near(shown(page, 1), BLUE)
    site.pages["/nova"] = picture(RED)
    execute(("UPDATE videos SET thumbnail_url=? WHERE id=1", (site.url + "/nova",)))
    page.resync()
    idle(page)
    page.view.viewport().grab()
    quiet(win, page)
    assert near(shown(page, 1), RED)


def test_reload_during_missing_response_fetches_new_address_without_user_input(library_page, site):
    from gui_qt.models.covers import Covers
    site.gate.clear()
    win, page = library_page(setup=covered(1, site))
    until(lambda: site.asked == ["/1"])
    site.pages["/1"] = 404
    site.pages["/nova"] = picture(RED)
    execute(("UPDATE videos SET thumbnail_url=? WHERE id=1", (site.url + "/nova",)))
    page.resync()
    idle(page)
    page.view.viewport().grab()
    site.gate.set()
    # Não chamar shown() até chegar a nova capa: a captura força outra pintura.
    cache = win.findChild(Covers)
    until(lambda: 1 in cache._images)
    assert site.asked == ["/1", "/nova"]
    assert near(shown(page, 1), RED)


def test_closing_while_loading_is_quick(library_page, site):
    site.gate.clear()
    win, page = library_page(setup=covered(6, site))
    page.view.viewport().grab()
    until(lambda: len(site.asked) == 2)
    started = time.monotonic()
    win.close()
    until(lambda: win._finished)
    assert time.monotonic() - started < 3


def test_a_thousand_covers_stay_within_the_limits(library_page, site, monkeypatch):
    from app import covers as service
    from gui_qt.models import covers as model
    monkeypatch.setattr(model, "MEMORY_LIMIT", 30 * 320 * 180 * 4)
    monkeypatch.setattr(service, "DISK_LIMIT", 400_000)
    win, page = library_page(setup=covered(1000, site))
    covers = win.findChild(model.Covers)
    bar = page.view.verticalScrollBar()
    slowest = 0
    while page.model.rowCount() < page.model.total or bar.value() < bar.maximum():
        bar.setValue(min(bar.maximum(), bar.value() + page.view.viewport().height()))
        started = time.perf_counter()
        page.view.viewport().grab()
        slowest = max(slowest, time.perf_counter() - started)
        assert len(covers._running) <= 2 and len(covers._waiting) <= 40 and covers.size <= model.MEMORY_LIMIT
        until(lambda: not page._loading)
        from PySide6.QtCore import QCoreApplication
        QCoreApplication.processEvents()
    page.view.viewport().grab()
    quiet(win, page)
    assert site.most <= 2 and covers.size <= model.MEMORY_LIMIT
    assert covers.size == sum(image.width() * image.height() * 4 for _, image in covers._images.values())
    assert sum(path.stat().st_size for path in service.cache_dir().iterdir()) <= 400_000
    assert near(shown(page, 1), BLUE) and slowest < 1


def test_recent_transcriptions_show_covers_too(library_page, site):
    from gui_qt.navigation import Page
    from gui_qt.pages import new_transcription
    win, page = library_page(setup=covered(1, site))
    win.pages["history"] = Page("history", "Nova transcrição", "download", new_transcription.create_page)
    new = win.navigate("history")
    until(lambda: new.recent.isVisible() and new.model.rowCount())
    new.recent.viewport().grab()
    quiet(win, page)
    pixel = new.recent.viewport().grab().toImage().pixelColor(100, 14)
    assert near((pixel.red(), pixel.green(), pixel.blue()), BLUE)
