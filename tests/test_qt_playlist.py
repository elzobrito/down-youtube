"""Prévia do link e escolha dos vídeos da lista. Só a consulta ao site é simulada."""

import subprocess
import time
from types import SimpleNamespace as N

import pytest

from test_qt_new_transcription import VIDEO, dialog, finished, page, rows, until
from test_qt_shell import qt_app, window_factory

LIST = "https://www.youtube.com/playlist?list=PL1"


def link(n):
    return f"https://www.youtube.com/watch?v=video{n:06}"


def video(n, **more):
    return N(**{"url": link(n), "title": f"Aula {n}", "channel": "Canal", "duration": 60.0, "thumbnail_url": None,
                "input_type": "url", "playlist_title": "Curso", "duplicate": False, "unavailable": None, **more})


class Site:
    """Resolvedor com respostas prontas; `hold` segura a resposta de um endereço."""

    def __init__(self, **answers):
        self.answers, self.calls, self.hold, self.cancelled = answers, [], set(), []

    def submit(self, inputs, **options):
        url = inputs[0]
        self.calls.append((url, bool(options.get("details"))))
        items = self.answers.get("lista" if "playlist" in url else "video", [])

        def snapshot():
            return N(status="running" if url in self.hold else "done" if items else "failed", items=items)

        return N(snapshot=snapshot, cancel=lambda: self.cancelled.append(url))


@pytest.fixture
def ready(page, monkeypatch):
    from gui_qt.pages import new_transcription as module
    monkeypatch.setattr(module, "preview_image", lambda *_: None)
    page._typing.setInterval(20)
    page.resolver = Site(lista=[video(1), video(2, unavailable="privado", title="[Private video]", duration=None),
                                video(3, duration=None), video(1, duplicate=True), video(4)],
                         video=[video(9, playlist_title=None, duration=3723)])
    return page


def seen(page, state="ready"):
    until(lambda: page.ahead.state == state and (state != "ready" or not page._previewing))


def chooser(page):
    from gui_qt.pages.playlist import PlaylistDialog
    until(lambda: any(d.isVisible() for d in page.findChildren(PlaylistDialog)))
    return page.findChildren(PlaylistDialog)[-1]


def values():
    return [row[0] for row in rows("SELECT input_value FROM jobs ORDER BY position")]


def test_preview_shows_title_channel_and_duration_without_creating_a_job(ready):
    ready.field.set_lines([VIDEO])
    seen(ready)
    assert ready.ahead.title.text() == "Aula 9" and ready.ahead.detail.text() == "Canal · 1:02:03"
    assert ready.ahead.isVisibleTo(ready) and not ready.ahead.pick.isVisibleTo(ready.ahead)
    assert values() == []
    ready.field.set_lines([VIDEO, link(2)])  # com várias entradas não há prévia
    assert ready.ahead.state == ""


def test_cancelled_preview_creates_nothing_and_late_answers_are_dropped(ready):
    site = ready.resolver
    site.hold = {VIDEO, LIST}
    ready.field.set_lines([VIDEO])
    until(lambda: site.calls)
    ready.ahead.stop.click()
    until(lambda: site.cancelled == [VIDEO])
    assert ready.ahead.state == "offer" and values() == []
    ready.ahead.see.click()
    until(lambda: len(site.calls) == 2)
    ready.field.set_lines([LIST])  # outra entrada: a resposta da anterior não pode aparecer
    until(lambda: len(site.calls) == 3)
    site.hold = {LIST}
    until(lambda: site.cancelled == [VIDEO, VIDEO] and len(ready.bridge._pending) <= 2)
    assert ready.ahead.state == "loading"
    site.hold = set()
    seen(ready)
    assert ready.ahead.title.text() == "Curso" and values() == []


def test_copied_link_is_not_looked_up_before_being_asked(ready, qt_app):
    ready.field.clear()
    qt_app.clipboard().setText(VIDEO)
    ready.offer_clipboard()
    assert ready.field.lines() == [VIDEO] and ready.ahead.state == "offer"
    time.sleep(.06)
    qt_app.processEvents()
    assert ready.resolver.calls == [] and not ready._typing.isActive()
    ready.ahead.see.click()
    seen(ready)


def test_failed_preview_still_lets_the_link_go(ready):
    ready.resolver.answers["video"] = []
    ready.field.set_lines([VIDEO])
    seen(ready, "failed")
    assert "não informou" in ready.ahead.detail.text() and ready.start.isEnabled()
    ready.resolver.answers["video"] = [video(9)]
    ready.submit(True)
    finished(ready, 1)
    assert values() == [link(9)] and ready.ahead.state == ""


def test_sending_does_not_wait_for_the_preview(ready):
    ready.resolver.hold = {VIDEO}
    ready.field.set_lines([VIDEO])
    until(lambda: ready.resolver.calls)
    ready.submit(False)
    until(lambda: ready.resolver.cancelled)
    ready.resolver.hold = set()
    until(lambda: values() == [link(9)])
    assert ready.resolver.calls == [(VIDEO, True), (VIDEO, False)]


def test_choosing_keeps_the_order_and_asks_the_site_only_once(ready):
    ready.field.set_lines([LIST])
    seen(ready)
    assert ready.ahead.title.text() == "Curso"
    assert ready.ahead.detail.text() == ("Lista com 5 vídeos · 2 min (mais 1 sem duração informada) · "
                                         "2 repetidos ou indisponíveis")
    ready.ahead.pick.click()
    box = chooser(ready)
    assert box.count.text() == "3 de 3 escolhidos · 2 min (mais 1 sem duração informada)"
    blocked = [box.model.data(box.model.index(n)) for n in (1, 3)]
    assert blocked[0].endswith("sem duração informada, privado") and blocked[1].endswith("repetido")
    box.model.mark([0, 1, 3], False)
    box.model.mark([1, 3], True)  # indisponível e repetido não podem ser marcados
    box.model.mark([0], True)
    box.model.mark([2], False)
    box.later.click()
    until(lambda: values() == [link(1), link(4)])
    assert rows("SELECT DISTINCT status FROM jobs") == [("draft",)]
    until(lambda: not ready.field.lines())
    assert ready.resolver.calls == [(LIST, True)]


def test_none_part_and_cancel(ready):
    ready.field.set_lines([LIST])
    ready.submit(True)
    assert "2 repetidos ou indisponíveis ficam de fora" in dialog(ready).text()
    dialog(ready, "Escolher vídeos")
    box = chooser(ready)
    box.none.click()
    assert not box.start.isEnabled() and box.count.text() == "0 de 3 escolhidos"
    box.filter.setText("aula 4")
    assert box.model.rowCount() == 1
    box.all.click()
    box.filter.clear()
    assert [item.value for item in box.model.chosen()] == [link(4)]
    box.cancel.click()
    assert values() == [] and ready.field.lines() == [LIST] and ready.start.isEnabled()
    ready.submit(True)
    dialog(ready, "Adicionar os 3")
    finished(ready, 3)
    assert values() == [link(1), link(3), link(4)]


def test_list_without_any_available_video_adds_nothing(ready):
    ready.resolver.answers["lista"] = [video(n, unavailable="privado") for n in (1, 2)]
    ready.field.set_lines([LIST])
    ready.submit(True)
    until(lambda: "Nenhum vídeo está disponível: privado." in ready.notice.text())
    assert values() == [] and ready.field.lines() == [LIST]


def test_another_login_looks_again(ready):
    ready.field.set_lines([LIST])
    seen(ready)
    ready.session.setCurrentIndex(ready.session.findData("firefox"))
    until(lambda: len(ready.resolver.calls) == 2)
    seen(ready)


def test_keyboard_marks_and_enter_in_the_filter_does_not_transcribe(ready):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    ready.resolver.answers["lista"] = [video(n) for n in range(10)]
    ready.field.set_lines([LIST])
    seen(ready)
    ready.ahead.pick.click()
    box = chooser(ready)
    until(box.view.hasFocus)
    for key, shift in ((Qt.Key.Key_Space, False), (Qt.Key.Key_Down, False), (Qt.Key.Key_Down, False),
                       (Qt.Key.Key_Space, True)):
        QTest.keyClick(box.view, key, Qt.KeyboardModifier.ShiftModifier if shift else Qt.KeyboardModifier.NoModifier)
    assert box.model.marked == [False] * 3 + [True] * 7
    QTest.mouseClick(box.view.viewport(), Qt.MouseButton.LeftButton,
                     pos=box.view.visualRect(box.model.index(1)).center())
    assert box.model.marked[:3] == [False, True, False]
    box.filter.setFocus()
    QTest.keyClick(box.filter, Qt.Key.Key_Return)
    assert box.isVisible() and box.view.hasFocus() and values() == []
    for button in (box.all, box.none, box.cancel, box.later, box.start, ready.ahead.see, ready.ahead.stop):
        assert button.accessibleName()
    box.reject()


def test_thousand_videos_open_filter_and_mark_without_freezing(ready):
    ready.resolver.answers["lista"] = [video(n) for n in range(1000)]
    ready.field.set_lines([LIST])
    seen(ready)
    began = time.perf_counter()
    ready.ahead.pick.click()
    box = chooser(ready)
    opened = time.perf_counter() - began
    slowest = 0
    for step in (lambda: box.filter.setText("aula 99"), box.filter.clear, box.none.click, box.all.click,
                 lambda: box.view.scrollToBottom()):
        began = time.perf_counter()
        step()
        box.grab()
        slowest = max(slowest, time.perf_counter() - began)
    assert opened < 2 and slowest < .5
    box.later.click()
    until(lambda: rows("SELECT count(*) FROM jobs") == [(1000,)], 20)
    assert values() == [link(n) for n in range(1000)]


def test_local_video_shows_its_name_duration_and_frame(page, tmp_path):
    from core.media_converter import find_ffmpeg
    from app.input_resolution import InputResolutionService
    try:
        path = tmp_path / "aula com espaço.mp4"
        subprocess.run([find_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:d=2", str(path)],
                       check=True, timeout=30)
    except Exception:
        pytest.skip("FFmpeg indisponível")
    page._typing.setInterval(20)
    page.resolver = InputResolutionService()
    page.field.set_lines([str(path)])
    seen(page)
    assert (page.ahead.title.text(), page.ahead.detail.text()) == (path.name, "0:02")
    colour = page.ahead.picture.image.pixelColor(50, 50)
    assert colour.red() > 200 and colour.green() < 40


def test_closing_the_window_stops_the_lookup(ready):
    ready.resolver.hold = {VIDEO}
    ready.field.set_lines([VIDEO])
    until(lambda: ready.resolver.calls)
    began = time.monotonic()
    ready.window_.close()
    until(lambda: ready.window_._finished)
    assert ready.resolver.cancelled == [VIDEO] and time.monotonic() - began < 2
