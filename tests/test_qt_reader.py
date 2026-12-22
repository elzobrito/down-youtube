"""Leitor: serviço e arquivos reais em banco e pastas isolados."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_qt_library import dialog, execute, idle, ids, insert, library_page, open_item, press, revise, rows, seed
from test_qt_shell import qt_app, until, window_factory

SEGMENTS = [{"start": 0, "end": 1.5, "text": "primeira fala"}, {"start": 1.5, "end": 3723.25, "text": "ação final"}]
LONG = "palavra " * 400 + "última"


def timed(tid, segments=SEGMENTS):
    return "UPDATE transcriptions SET segments_json=? WHERE id=?", (json.dumps(segments), tid)


def media(tid, **paths):
    return tuple((f"UPDATE videos SET {key}=? WHERE id=?", (str(path), tid)) for key, path in paths.items())


def popup(reader, button):
    """Abre o menu do botão e devolve {texto: ação}."""
    from PySide6.QtWidgets import QMenu
    button.click()
    menu = [m for m in reader.findChildren(QMenu) if m.isVisible()][-1]
    return {action.text(): action for action in menu.actions() if action.text()}


def choose(reader, button, text):
    action = popup(reader, button)[text]
    assert action.isEnabled()
    action.trigger()
    action.parent().close()


# Abrir e ler


def test_opens_by_click_double_click_and_enter(library_page):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, page = library_page(3)
    view, left = page.view, Qt.MouseButton.LeftButton
    for gesture in (
            lambda at: QTest.mouseClick(view.viewport(), left, pos=at),
            lambda at: (QTest.mouseClick(view.viewport(), left, pos=at), QTest.mouseDClick(view.viewport(), left, pos=at)),
            lambda at: QTest.keyClick(view, Qt.Key.Key_Return)):
        index = page.model.index(1)
        view.setCurrentIndex(index)
        gesture(view.visualRect(index).center())
        until(lambda: page.reader.detail)
        assert page.reader.detail["id"] == 2 and page.reader.text.toPlainText() == "texto"
        page.reader.back.click()
        assert page.deck.currentWidget() is page.browser


def test_find_ignores_case_and_accents_and_walks_both_ways(library_page):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    text = "😀 A Ação começa.\nacao no meio. " + "x " * 4000 + "\nFim da AÇÃO 😀 ação"
    win, page = library_page(setup=lambda: execute(*insert(1, title="t", text=text)))
    open_item(page, 1)
    reader = page.reader

    def marked():
        return [mark.cursor.selectedText() for mark in reader.text.extraSelections()]

    QTest.keyClick(reader.back, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert QApplication.focusWidget() is reader.find
    reader.find.setText("açao")
    assert marked() == ["Ação", "acao", "AÇÃO", "ação"] and reader.count.text() == "1 de 4"
    top = reader.text.verticalScrollBar().value()
    QTest.keyClick(reader.find, Qt.Key.Key_Return)
    assert reader.count.text() == "2 de 4"
    reader.next.click()
    assert reader.count.text() == "3 de 4" and reader.text.verticalScrollBar().value() > top
    assert text.encode("utf-16-le")[:reader.text.textCursor().position() * 2].decode("utf-16-le").endswith("Fim da ")
    QTest.keyClick(reader.find, Qt.Key.Key_F3)
    QTest.keyClick(reader.find, Qt.Key.Key_F3)
    assert reader.count.text() == "1 de 4"
    QTest.keyClick(reader.find, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert reader.count.text() == "4 de 4"
    reader.find.setText("inexistente")
    assert reader.count.text() == "Não encontrado" and not marked() and not reader.next.isEnabled()
    QTest.keyClick(reader.find, Qt.Key.Key_Escape)
    assert not reader.find.text() and not reader.count.text()
    reader.find.setText("(")  # nunca é expressão regular
    assert reader.count.text() == "Não encontrado"


def test_find_in_a_long_text_marks_only_around_the_current(library_page):
    import time
    from gui_qt.pages.reader import MARKED
    win, page = library_page(setup=lambda: execute(*insert(1, title="t", text="uma palavra qualquer " * 50000)))
    open_item(page, 1)
    start = time.monotonic()
    page.reader.find.setText("palavra")
    page.reader.step(True)
    assert time.monotonic() - start < 5
    assert page.reader.count.text() == "50.000 de 50.000" and len(page.reader.text.extraSelections()) <= MARKED


def test_every_control_is_visible_at_the_smallest_size(library_page, tmp_path):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit, QPushButton
    group = {}

    def setup():
        from app.library import create_comparison_group
        from database import add_video
        group.update(create_comparison_group(add_video("https://example.org/g", title="Título " * 40),
                                             active_text="ativa", alternative_text="outra"))

    win, page = library_page(setup=setup)
    open_item(page, group["active_id"])
    reader = page.reader
    reader.sources.buttons[group["alternative_id"]].click()
    until(lambda: reader.detail and not reader.detail["is_effective"])
    win.resize(1000, 650)
    reader.find.setText("a")
    QTest.qWait(50)
    shown = [w for kind in (QPushButton, QLineEdit) for w in reader.findChildren(kind) if w.isVisible()]
    shown += [reader.count, reader.mode, reader.header.picture]
    for widget in shown:
        area = widget.geometry().translated(widget.parentWidget().mapTo(reader, widget.parentWidget().rect().topLeft()))
        assert reader.rect().contains(area), widget
        if isinstance(widget, QPushButton):
            assert widget.width() >= widget.sizeHint().width(), widget.text()
    line = (reader.mode, reader.count, reader.find, reader.previous, reader.next)
    assert all(a.geometry().right() < b.geometry().left() for a, b in zip(line, line[1:]))
    assert reader.text.height() > 150


# Exportar


def read_export(path):
    kind = path.suffix[1:]
    if kind == "docx":
        import docx
        return "\n".join(p.text for p in docx.Document(str(path)).paragraphs)
    if kind == "pdf":
        return subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True, capture_output=True).stdout.decode()
    return path.read_text(encoding="utf-8")


def export(page, kind, path):
    from PySide6.QtWidgets import QFileDialog
    from app.library import EXPORT_FORMATS
    choose(page.reader, page.reader.export, f"{EXPORT_FORMATS[kind]} (.{kind})")
    box = page.reader.findChild(QFileDialog)
    name = Path(box.selectedFiles()[0]).name
    box.fileSelected.emit(str(path))
    idle(page)
    box.close()
    until(lambda: page.reader.findChild(QFileDialog) is None)
    return name


def test_exports_the_chosen_version_in_all_formats(library_page, tmp_path):
    from app.library import EXPORT_FORMATS

    def setup():
        execute(*insert(1, title='Aula 1/2: "zeta"', text="original ação"), timed(1))
        revise(1, improved="aprimorado ação", study="# Estudo")
        execute(("UPDATE transcription_revisions SET improved_segments_json=?", (json.dumps(SEGMENTS[1:]),)))

    win, page = library_page(setup=setup)
    open_item(page, 1)
    expected = {"Original": "original ação", "Aprimorada": "aprimorado ação", "Estudo": "# Estudo"}
    for mode, text in expected.items():
        page.reader.mode.setCurrentText(mode)
        # O Estudo não tem tempos próprios: a legenda sairia com as falas da Aprimorada.
        kinds = [kind for kind in EXPORT_FORMATS if mode != "Estudo" or kind not in ("srt", "vtt")]
        enabled = [action.isEnabled() for action in popup(page.reader, page.reader.export).values()]
        assert enabled == [kind in kinds for kind in EXPORT_FORMATS]
        for kind in kinds:
            path = tmp_path / f"{mode}.{kind}"
            assert export(page, kind, path) == f"Aula 1 2 zeta - {mode.lower()}.{kind}"
            assert page.notice.text() == f"Exportado: {path.name}"
            content = read_export(path)
            if kind in ("srt", "vtt"):
                assert "ação final" in content and ("primeira fala" in content) == (mode == "Original")
                assert ("01:02:03,250" if kind == "srt" else "01:02:03.250") in content
                assert content.startswith("1\n" if kind == "srt" else "WEBVTT\n")
            else:
                assert text in content
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]


def test_export_without_times_offers_only_text_formats(library_page):
    win, page = library_page(1)
    open_item(page, 1)
    enabled = {text for text, action in popup(page.reader, page.reader.export).items() if action.isEnabled()}
    assert enabled == {"Texto (.txt)", "Word (.docx)", "PDF (.pdf)", "Markdown (.md)"}


def test_pdf_keeps_the_whole_text_of_a_long_paragraph(library_page, tmp_path):
    win, page = library_page(setup=lambda: execute(*insert(1, title="t", text=LONG)))
    open_item(page, 1)
    export(page, "pdf", tmp_path / "a.pdf")
    assert read_export(tmp_path / "a.pdf").split()[1:] == LONG.split()


def test_failed_export_keeps_the_existing_file_and_says_why(library_page, tmp_path, monkeypatch):
    from core.exporter import Exporter

    def broken(text, path, title):
        Path(path).write_bytes(b"metade")
        raise OSError("disco cheio")

    monkeypatch.setattr(Exporter, "to_docx", staticmethod(broken))
    win, page = library_page(1)
    open_item(page, 1)
    target = tmp_path / "a.docx"
    target.write_text("antigo")
    export(page, "docx", target)
    assert "disco cheio" in page.notice.text() and target.read_text() == "antigo" and page.reader.export.isEnabled()
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["a.docx"]
    export(page, "txt", tmp_path / "sem extensão")
    assert (tmp_path / "sem extensão.txt").read_text() == "texto"


# Mídia


def test_opens_media_folder_and_copies_link(library_page, tmp_path, monkeypatch, qt_app):
    from gui_qt.pages import reader as module
    audio, video = tmp_path / "á b#1.mp3", tmp_path / "v.mp4"
    audio.write_bytes(b"a")
    video.write_bytes(b"v")
    opened = []
    monkeypatch.setattr(module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)

    def setup():
        seed(3)
        execute(*media(1, audio_path=audio, video_path=video), *media(2, audio_path=tmp_path / "sumiu.mp3"))

    win, page = library_page(setup=setup)
    open_item(page, 1)
    reader = page.reader
    for button in (reader.audio, reader.video, reader.folder):
        button.click()
    assert opened == [str(audio), str(video), str(tmp_path)]
    reader.copy_link.click()
    assert qt_app.clipboard().text() == "https://example.org/1" and page.notice.text() == "Link copiado."
    video.unlink()  # some com a tela aberta
    reader.video.click()
    assert len(opened) == 3 and "não está mais" in page.notice.text() and not reader.video.isEnabled()
    for tid in (2, 3):  # sem mídia, o texto continua útil
        reader.back.click()
        open_item(page, tid)
        assert not any(b.isEnabled() for b in (reader.audio, reader.video, reader.folder))
        assert "não foi guardado" in reader.audio.toolTip()
        assert all(b.isEnabled() for b in (reader.copy, reader.export, reader.mode, reader.copy_link, reader.more))
        actions = popup(reader, reader.more)
        assert actions["Transcrever de novo"].isEnabled() and not actions["Apagar áudio…"].isEnabled()


def test_transcribe_again_waits_in_the_queue_and_keeps_the_text(library_page, tmp_path, monkeypatch):
    from gui_qt.navigation import PAGES
    local = tmp_path / "aula.mp3"
    local.write_bytes(b"a")

    def setup():
        seed(3)
        execute(("UPDATE videos SET url=? WHERE id=2", (str(local),)),
                ("UPDATE videos SET url='/nao/existe.mp3' WHERE id=3", ()))

    win, page = library_page(setup=setup)
    win.pages["queue"] = next(p for p in PAGES if p.name == "queue")
    for tid, kind, value in ((1, "url", "https://example.org/1"), (2, "local", str(local))):
        open_item(page, tid)
        choose(page.reader, page.reader.more, "Transcrever de novo")
        until(lambda: win.stack.currentWidget() is not page)
        (status, found, entry, options), = rows(
            "SELECT status, input_type, input_value, options_json FROM jobs WHERE input_value=?", value)
        assert (status, found) == ("draft", kind) and json.loads(options)["on_duplicate"] == "reprocess"
        win.navigate("library")
        idle(page)
        page.reader.back.click()
    open_item(page, 3)
    choose(page.reader, page.reader.more, "Transcrever de novo")
    idle(page)
    assert "origem não está mais" in page.notice.text()
    assert rows("SELECT COUNT(*) FROM jobs") == [(2,)] and rows("SELECT COUNT(*) FROM transcriptions") == [(3,)]


def test_convert_opens_the_screen_with_the_media(library_page, tmp_path):
    from gui_qt.navigation import PAGES
    video = tmp_path / "aula.mp4"
    video.write_bytes(b"x")

    def setup():
        seed(1)
        execute(*media(1, video_path=video, audio_path=tmp_path / "sumiu.mp3"))

    win, page = library_page(setup=setup)
    win.pages["convert"] = next(p for p in PAGES if p.name == "convert")
    open_item(page, 1)
    actions = popup(page.reader, page.reader.more)
    assert not actions["Converter áudio…"].isEnabled()
    actions["Converter vídeo…"].trigger()
    convert = win.stack.currentWidget()
    assert convert is not page
    until(lambda: convert.items)
    assert [item.path for item in convert.items] == [str(video)]
    # Só abre a tela: nada é convertido nem transcrito sem o usuário mandar.
    until(lambda: not convert._studying)
    assert rows("SELECT COUNT(*) FROM jobs") == [(0,)] and video.read_bytes() == b"x"


def listed(box):
    from PySide6.QtWidgets import QPlainTextEdit
    return box.findChild(QPlainTextEdit).toPlainText().splitlines()


def kept(name):
    """Só dentro da pasta de dados o modo isolado deixa apagar."""
    from config import Config
    path = Config().data_dir / name
    path.write_bytes(b"x")
    return path


def test_erasing_media_shows_all_of_many_users(library_page):
    from PySide6.QtWidgets import QPlainTextEdit
    count, paths = 130, []

    def setup():
        paths.append(kept("a.mp3"))
        seed(count, title="Aula com um\nnome comprido " + "x" * 90)
        execute(*(command for tid in range(1, count + 1) for command in media(tid, audio_path=paths[0])))

    win, page = library_page(setup=setup)
    open_item(page, page.model.items[0]["id"])
    choose(page.reader, page.reader.more, "Apagar áudio…")
    box = dialog(page)
    assert listed(box) == [f"nº {tid} — Aula com um nome comprido {'x' * 90}" for tid in range(1, count + 1)]
    assert "este arquivo: 130" in box.text()
    lines, cancel = box.findChild(QPlainTextEdit), box.defaultButton()
    assert lines.isVisible() and lines.isReadOnly() and lines.verticalScrollBar().maximum() > 0
    assert box.height() < 600 and cancel.mapTo(box, cancel.rect().topLeft()).y() > lines.geometry().bottom()
    press(page, "Apagar áudio")
    until(lambda: not paths[0].exists())


def test_media_is_kept_for_a_draft_and_when_the_confirmation_is_stale(library_page):
    paths = []

    def setup():
        paths.append(kept("aula.mp3"))
        seed(2)
        execute(("UPDATE videos SET url=? WHERE id=1", (str(paths[0]),)), *media(1, audio_path=paths[0]))

    win, page = library_page(setup=setup)
    audio, reader = paths[0], page.reader
    open_item(page, 1)
    choose(reader, reader.more, "Transcrever de novo")
    until(lambda: win.stack.currentWidget() is not page)
    win.navigate("library")
    idle(page)
    choose(reader, reader.more, "Apagar áudio…")
    press(page, "Apagar áudio")
    idle(page)
    assert audio.exists() and "em uso" in page.notice.text()
    assert rows("SELECT status, input_value FROM jobs") == [("draft", str(audio))]

    execute(("DELETE FROM jobs", ()))
    choose(reader, reader.more, "Apagar áudio…")
    assert listed(dialog(page)) == ["nº 1 — Aula 00001"]
    execute(("DELETE FROM transcriptions WHERE id=1", ()))  # a lista mostrada ficou vazia
    press(page, "Apagar áudio")
    idle(page)
    assert audio.exists() and "mudaram" in page.notice.text()
    assert rows("SELECT audio_path FROM videos WHERE id=1") == [(str(audio),)]


def test_erasing_media_lists_every_user_and_keeps_the_texts(library_page):
    paths = []

    def setup():
        paths.extend(kept(name) for name in ("a.mp3", "v.mp4"))
        seed(3)
        execute(*media(1, audio_path=paths[0], video_path=paths[1]), *media(2, audio_path=paths[0]))

    win, page = library_page(setup=setup)
    audio, video = paths
    open_item(page, 1)
    reader = page.reader
    before = rows("SELECT * FROM transcriptions ORDER BY id")
    choose(reader, reader.more, "Apagar áudio…")
    box = dialog(page)
    assert str(audio) in box.text() and listed(box) == ["nº 1 — Aula 00001", "nº 2 — Aula 00002"]
    assert "mantidos" in box.text() and box.defaultButton().text() == "Cancelar"
    box.reject()
    idle(page)
    assert audio.exists()

    choose(reader, reader.more, "Apagar áudio…")
    dialog(page)
    execute(*media(3, audio_path=audio))  # a lista mostrada deixou de ser verdadeira
    press(page, "Apagar áudio")
    idle(page)
    assert audio.exists() and "mudaram" in page.notice.text()

    execute(("INSERT INTO jobs(id,status,input_type,input_value) VALUES('j','queued','local',?)", (str(audio),)))
    choose(reader, reader.more, "Apagar áudio…")
    press(page, "Apagar áudio")
    idle(page)
    assert audio.exists() and "em uso" in page.notice.text()
    execute(("DELETE FROM jobs", ()))

    choose(reader, reader.more, "Apagar áudio…")
    press(page, "Apagar áudio")
    until(lambda: not audio.exists())
    until(lambda: reader.video.isEnabled())
    assert video.exists() and not reader.audio.isEnabled() and "foi apagado" in page.notice.text()
    assert rows("SELECT id FROM videos WHERE audio_path IS NOT NULL") == []
    assert rows("SELECT * FROM transcriptions ORDER BY id") == before and reader.text.toPlainText() == "texto"


def test_deleting_the_record_keeps_the_media(library_page, tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"a")
    win, page = library_page(setup=lambda: (seed(1), execute(*media(1, audio_path=audio))))
    open_item(page, 1)
    page.reader.delete.click()
    assert "mídia serão mantidos" in dialog(page).text()
    press(page, "Excluir")
    idle(page)
    assert audio.exists() and rows("SELECT COUNT(*) FROM transcriptions") == [(0,)]


# Versão ativa


@pytest.fixture
def compared(library_page):
    def create(revised=False):
        group = {}

        def setup():
            from app.library import create_comparison_group
            from database import add_video
            seed(1)
            video = add_video("https://example.org/grupo", title="Grupo")
            group.update(create_comparison_group(video, active_text="fala ouvida", alternative_text="legenda pronta"))
            if revised:
                revise(group["active_id"])

        win, page = library_page(setup=setup)
        open_item(page, group["active_id"])
        return page, group["active_id"], group["alternative_id"]

    return create


def show(reader, tid):
    reader.sources.buttons[tid].click()
    until(lambda: reader.detail and reader.detail["id"] == tid)


def offered(reader):
    return {key: button.text() for key, button in reader.sources.buttons.items()}


def effective():
    return rows("SELECT id FROM transcriptions WHERE comparison_group IS NOT NULL AND is_effective=1")


def test_only_comparisons_show_versions(compared):
    page, active, other = compared()
    reader = page.reader
    assert reader.side.isVisible() and not reader.activate.isVisible()
    assert offered(reader) == {active: "Whisper · em uso", other: "Legenda do autor",
                               "caption_auto": "Buscar legenda automática"}
    assert reader.revision.text().startswith("Origem: Whisper")
    show(reader, other)
    assert reader.revision.text().startswith("Origem: Legenda do autor   ·   2 palavras")
    reader.back.click()
    open_item(page, 1)
    assert not reader.side.isVisible() and reader.revision.text().startswith("Origem: Whisper")


def test_comparing_changes_nothing_and_activating_switches_everywhere(compared):
    from app import library
    page, active, other = compared()
    reader = page.reader
    show(reader, other)
    assert reader.text.toPlainText() == "legenda pronta" and not reader.used.isEnabled()
    assert effective() == [(active,)] and active in ids(page)
    reader.activate.click()
    until(lambda: reader.detail and reader.detail["is_effective"])
    idle(page)
    assert reader.detail["id"] == other and not reader.activate.isVisible()
    assert effective() == [(other,)] and other in ids(page) and active not in ids(page)
    assert library.query_transcriptions(query="ouvida")["total"] == 0
    assert library.query_transcriptions(query="pronta")["total"] == 1
    jobs = rows("SELECT transcription_id, op FROM rag_index_jobs WHERE status='queued' ORDER BY id")
    assert jobs[-2:] == [(active, "forget"), (other, "index")]


def test_activating_warns_about_an_approved_revision(compared):
    page, active, other = compared(revised=True)
    show(page.reader, other)
    page.reader.activate.click()
    assert "revisão aprovada" in dialog(page).text()
    press(page, "Cancelar")
    idle(page)
    assert effective() == [(active,)]
    page.reader.activate.click()
    press(page, "Usar esta versão")
    until(lambda: effective() == [(other,)])
    idle(page)
    assert rows("SELECT COUNT(*) FROM transcription_revisions WHERE status='approved'") == [(1,)]


def test_activating_is_refused_when_the_versions_changed(compared):
    page, active, other = compared()
    show(page.reader, other)
    revise(active)  # aprovada em outra janela: o aviso não foi mostrado
    page.reader.activate.click()
    idle(page)
    assert effective() == [(active,)] and "mudou" in page.notice.text()


def test_deleting_the_inactive_version_keeps_the_active(compared):
    page, active, other = compared()
    show(page.reader, other)
    page.reader.delete.click()
    box = dialog(page)
    assert "não é a versão ativa" in box.text() and f"nº {active}" not in box.text()
    press(page, "Excluir")
    until(lambda: page.reader.detail and page.reader.detail["id"] == active)
    assert effective() == [(active,)] and rows("SELECT COUNT(*) FROM transcriptions WHERE id=?", other) == [(0,)]
    assert not page.reader.side.isVisible() and active in ids(page)


def test_old_interface_deletes_the_active_version_and_the_reader_follows(compared, tmp_path):
    """Qt → Tkinter → Qt: a aba antiga real, em outro processo, sobre o mesmo banco."""
    import os
    page, active, other = compared()
    code = f"""
import tkinter as tk
from tkinter import ttk
import gui.tabs.library_tab as module
module.messagebox.askyesno = lambda *a, **k: True
root = tk.Tk()
tab = module.LibraryTab(ttk.Notebook(root), app=type("App", (), dict(root=root, style=ttk.Style(root)))())
root.update()
before = tab.tree.get_children()
tab.tree.selection_set("{active}")
tab._delete_selected()
print(" ".join(before), "|", " ".join(tab.tree.get_children()))
root.destroy()
"""
    old = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[1], env=dict(os.environ),
                         capture_output=True, text=True, timeout=60)
    if "TclError" in old.stderr and "display" in old.stderr:
        pytest.skip("Sem tela para o Tkinter")
    assert old.returncode == 0, old.stderr
    before, after = (set(part.split()) for part in old.stdout.strip().splitlines()[-1].split("|"))
    assert (before, after) == ({str(active), "1"}, {str(other), "1"})
    page.reader.used.click()  # a tela ainda mostra a versão que foi excluída
    idle(page)
    assert "mudou" in page.notice.text() and page.deck.currentWidget() is page.browser
    assert other in ids(page) and active not in ids(page) and effective() == [(other,)]
    open_item(page, other)
    assert page.reader.text.toPlainText() == "legenda pronta" and not page.reader.side.isVisible()
    last = dict(rows("SELECT transcription_id, op FROM rag_index_jobs ORDER BY id"))
    assert (last[active], last[other]) == ("forget", "index")


# Legendas do site e capa


@pytest.fixture
def remote(library_page, monkeypatch):
    """Leitor aberto em um vídeo da internet; `answers` diz o que o site responde a cada pedido."""
    from threading import Event

    from app import captions
    answers, gate = {}, Event()
    gate.set()

    def fetcher(url, *, allow_author, cancel_check, **_):
        while not gate.wait(0.01):
            if cancel_check():
                return captions.CaptionFetchOutcome(cancelled=True)
        kind = "caption_author" if allow_author else "caption_auto"
        info = {"id": "v", "language": "pt"}
        text = answers.get(kind)
        if not isinstance(text, str):
            return captions.CaptionFetchOutcome(video_info=info, reason="O site recusou.", absent=text is None)
        segments = [{"start": 0, "end": 2, "text": text}]
        return captions.CaptionFetchOutcome(captions.CaptionResult(kind, "pt", text, segments, info), info)

    real = captions.add_caption_version
    monkeypatch.setattr(captions, "add_caption_version", lambda *a, **k: real(*a, fetcher=fetcher, **k))
    win, page = library_page(setup=lambda: execute(*insert(1, title="Aula", text="fala ouvida")))
    open_item(page, 1)
    return page, page.reader, answers, gate


def fetch(reader, kind):
    reader.sources.buttons[kind].click()
    until(lambda: not reader.fetching and reader.detail)


def test_a_caption_is_fetched_shown_and_kept_apart(remote):
    page, reader, answers, _ = remote
    answers.update(caption_auto="legenda do site", caption_author="legenda da autora")
    assert offered(reader) == {1: "Whisper", "caption_author": "Buscar legenda do autor",
                               "caption_auto": "Buscar legenda automática"}
    reader.sources.buttons["caption_auto"].setFocus()
    fetch(reader, "caption_auto")
    auto = reader.detail["id"]
    assert reader.text.toPlainText() == "legenda do site" and "guardada" in page.notice.text()
    assert effective() == [(1,)] and ids(page) == [1] and reader.sources.buttons[auto].hasFocus()
    show(reader, 1)
    assert reader.text.toPlainText() == "fala ouvida"
    fetch(reader, "caption_author")
    assert [button.isChecked() for button in reader.sources.buttons.values()] == [False, True, False]
    show(reader, 1)
    choose(reader, reader.side, f"Com Legenda automática nº {auto}")
    until(lambda: page.compare.data)
    assert [version["id"] for version in page.compare.data["versions"]] == [1, auto]


def test_a_missing_caption_is_not_offered_again_but_a_failure_is(remote):
    page, reader, answers, _ = remote
    answers["caption_auto"] = False  # recusada
    fetch(reader, "caption_auto")
    assert "O site recusou." in page.notice.text() and reader.sources.buttons["caption_auto"].isEnabled()
    fetch(reader, "caption_author")
    assert page.notice.text() == "Este vídeo não tem legenda do autor."
    assert offered(reader)["caption_author"] == "Sem legenda do autor"
    assert not reader.sources.buttons["caption_author"].isEnabled()
    assert rows("SELECT COUNT(*) FROM transcriptions") == [(1,)] and reader.detail["id"] == 1


def test_fetching_can_be_cancelled_and_locks_changes_meanwhile(remote):
    page, reader, answers, gate = remote
    answers["caption_auto"] = "legenda do site"
    gate.clear()
    for leave in (reader.sources.buttons["caption_auto"].click, reader.back.click):
        reader.sources.buttons["caption_auto"].click()
        assert offered(reader)["caption_auto"] == "Cancelar busca"
        assert not reader.delete.isEnabled() and not reader.more.isEnabled() and reader.copy.isEnabled()
        leave()
        assert not reader.fetching
        until(lambda: not page.bridge._pending)
        if reader.detail:
            assert reader.delete.isEnabled() and offered(reader)["caption_auto"] == "Buscar legenda automática"
    assert rows("SELECT COUNT(*) FROM transcriptions") == [(1,)]


def test_a_local_file_offers_no_captions(library_page):
    win, page = library_page(setup=lambda: execute(
        *insert(1, title="Aula", text="t"), ("UPDATE videos SET url=? WHERE id=?", ("/tmp/aula.mp4", 1))))
    open_item(page, 1)
    assert not page.reader.sources.buttons


def test_the_cover_is_shown_and_follows_the_item(library_page, monkeypatch):
    from PySide6.QtGui import QColor, QPixmap
    from gui_qt.models.covers import Covers
    win, page = library_page(2)
    red = QPixmap(480, 270)
    red.fill(QColor("red"))
    monkeypatch.setattr(Covers, "image", lambda self, item, size=None: red if item["video_id"] == 1 else None)
    header = page.reader.header

    def color():
        shot = header.picture.grab().toImage()
        return shot.pixelColor(shot.width() // 4, shot.height() // 10).name()

    open_item(page, 1)
    assert color() == "#ff0000"
    page.reader.back.click()
    open_item(page, 2)
    assert color() != "#ff0000" and header.image is None
