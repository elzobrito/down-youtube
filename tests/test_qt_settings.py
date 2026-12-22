"""Tela de Configurações com banco isolado; memória e avisos simulados."""

import threading

import pytest

from app import settings
from test_qt_shell import qt_app, until, window_factory

REAL = {name: getattr(settings, name) for name in ("save_settings", "get_setting_value")}


@pytest.fixture
def page(window_factory, monkeypatch):
    from config import Config
    from database import init_database

    win = window_factory()
    monkeypatch.setattr(settings, "save_settings", REAL["save_settings"])
    Config._instance = None
    init_database()
    page = win.navigate("settings")
    until(lambda: page._stored is not None)
    yield page
    win.close()
    until(lambda: win._finished)
    Config._instance = None


def stored():
    return settings.get_all_settings()


def choose(field, data):
    assert field.findData(data) >= 0
    field.setCurrentIndex(field.findData(data))


def save(page):
    page.save_button.click()
    until(lambda: not page._saving and not page.edited())


def dialog(page, pick):
    from PySide6.QtWidgets import QMessageBox
    boxes = lambda: [b for b in page.findChildren(QMessageBox) if b.isVisible()]
    until(boxes)
    next(b for b in boxes()[0].buttons() if b.text() == pick).click()


def test_every_tkinter_setting_is_on_the_page(page):
    import ast
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "gui/tabs/settings_tab.py"
    function = next(n for n in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
                    if isinstance(n, ast.FunctionDef) and n.name == "_save_settings")
    saved = next(n.value for n in ast.walk(function) if isinstance(n, ast.Assign) and n.targets[0].id == "updates")
    assert {key.value for key in saved.keys} - {"theme"} == set(page.fields)


def test_all_fields_are_saved_and_come_back(page):
    from gui_qt.widgets.hero import Check
    from PySide6.QtWidgets import QLineEdit
    assert not page.save_button.isEnabled()
    texts = {
        "whisper_long_audio_threshold_seconds": ("7,5", "450"), "whisper_chunk_seconds": ("2", "120"),
        "whisper_chunk_overlap_seconds": ("3", "3"), "whisper_threads": ("4", "4"), "whisper_beam_size": ("5", "5"),
        "whisper_best_of": ("8", "8"), "whisper_max_context": ("-1", "-1"),
        "ollama_url": ("http://servidor:1", "http://servidor:1"),
    }
    before, expected = stored(), {}
    for key, field in page.fields.items():
        if isinstance(field, Check):
            field.click()
            expected[key] = "0" if before[key] == "1" else "1"
        elif isinstance(field, QLineEdit):
            typed, expected[key] = texts.get(key, (f" /x/{key} ", f"/x/{key}"))
            field.setText(typed)
    for key, value in (("whisper_language", "japanese"), ("asr_audio_preprocess", "speech"),
                       ("rag_embedding_provider", "hash")):
        choose(page.fields[key], value)
        expected[key] = value
    save(page)
    after = stored()
    assert {key: after[key] for key in expected} == expected and set(expected) == set(page.fields)
    assert {key: after[key] for key in before if key not in expected} == {
        key: before[key] for key in before if key not in expected}
    assert "não encontrei: FFmpeg, Whisper, Modelo do Whisper, Arquivo de cookies, Modelo de detecção" in page.notice.text()
    assert page.fields["whisper_long_audio_threshold_seconds"].text() == "7,5"


def test_invalid_values_save_nothing_and_are_pointed_out(page):
    before = stored()
    for key, text in (("whisper_chunk_seconds", "1"), ("whisper_chunk_overlap_seconds", "60"),
                      ("whisper_beam_size", "9"), ("whisper_threads", "x"), ("ollama_url", "localhost"),
                      ("whisper_long_audio_threshold_seconds", "inf"), ("ffmpeg_path", "")):
        page.fields[key].setText(text)
    page.fields["keep_audio"].click()
    assert page.advanced.isHidden()
    page.save()
    shown = {key for key, label in page.problems.items() if not label.isHidden()}
    assert shown == {"whisper_chunk_overlap_seconds", "whisper_beam_size", "whisper_threads", "ollama_url",
                     "whisper_long_audio_threshold_seconds", "ffmpeg_path"}
    assert "Nada foi salvo" in page.notice.text() and stored() == before
    page.discard()
    assert not page.edited() and not page.notice.text() and all(p.isHidden() for p in page.problems.values())
    # Problema só nos ajustes avançados: eles se abrem.
    page.fields["whisper_threads"].setText("-1")
    page.save()
    assert page.advanced.isVisible() and page.fields["whisper_threads"].hasFocus()


def test_only_changes_are_written_and_pending_edits_survive_a_reload(page):
    page.fields["ollama_model"].setText("meu")
    # Outra janela grava enquanto há uma mudança pendente aqui.
    settings.save_settings({"whisper_threads": "6", "keep_video": "1"})
    page.window_.navigate("queue")
    page.window_.navigate("settings")
    until(lambda: page.fields["whisper_threads"].text() == "6")
    assert page.fields["ollama_model"].text() == "meu" and page.fields["keep_video"].isChecked()
    settings.save_settings({"whisper_beam_size": "3"})
    save(page)
    after = stored()
    assert (after["ollama_model"], after["whisper_threads"], after["whisper_beam_size"]) == ("meu", "6", "3")


def test_long_audio_limit_of_one_hour_is_shown_and_kept(page):
    long, piece = "whisper_long_audio_threshold_seconds", "whisper_chunk_seconds"
    page.fields[long].setText("60")
    page.fields[piece].setText("2")
    save(page)
    assert page.fields[long].text() == "60"
    page.window_.navigate("queue")
    page.window_.navigate("settings")
    page.fields["ollama_model"].setText("meu")
    save(page)
    after = stored()
    assert (after[long], after[piece], after["ollama_model"]) == ("3600", "120", "meu")
    # O par do padrão antigo é mostrado como o trabalho o executa.
    pair = {long: "3600", piece: "1800"}
    assert [settings.form_values({**after, **pair})[key] for key in pair] == ["10", "5"]
    assert settings.form_values({**after, long: "600", piece: "1800"})[piece] == "30"
    settings.save_settings(pair)
    page.window_.navigate("queue")
    page.window_.navigate("settings")
    until(lambda: page.fields[long].text() == "10")
    page.fields[piece].setText("2")
    save(page)
    assert (stored()[long], stored()[piece], page.fields[long].text()) == ("600", "120", "10")


@pytest.mark.parametrize("value", ["pt", "PT", "portuguese"])
def test_window_with_old_values_does_not_undo_the_other_one(page, value):
    """A tela mostra formas normalizadas; um campo não editado nunca é gravado."""
    messy = {"whisper_language": value, "whisper_threads": " 4", "output_dir": "~/x "}
    settings.save_settings(messy)
    page.window_.navigate("queue")
    page.window_.navigate("settings")
    until(lambda: page._stored["whisper_language"] == value)
    page.fields["ollama_model"].setText("meu")
    settings.save_settings({"whisper_language": "english"})  # a segunda janela
    save(page)
    after = stored()
    assert (after["whisper_language"], after["ollama_model"]) == ("english", "meu")
    assert {key: after[key] for key in ("whisper_threads", "output_dir")} == {
        "whisper_threads": " 4", "output_dir": "~/x "}
    assert page.fields["whisper_language"].currentData() == "english"


def test_failed_save_keeps_the_edits(page, monkeypatch):
    def fail(values):
        raise OSError("disco cheio")
    monkeypatch.setattr(settings, "save_settings", fail)
    page.fields["ollama_model"].setText("meu")
    page.save()
    until(lambda: "disco cheio" in page.notice.text())
    assert page.edited() == {"ollama_model"} and page.save_button.isEnabled()


def test_theme_about_and_notification(page, monkeypatch):
    from gui_qt import theme
    from gui_qt.pages import settings as module
    win = page.window_
    page.look.setCurrentIndex(page.look.findData(theme.DARK))
    page.look.activated.emit(page.look.currentIndex())
    assert win.theme == theme.DARK
    until(lambda: stored()["theme"] == theme.DARK)
    win.toggle_theme()
    assert page.look.currentData() == theme.LIGHT
    until(lambda: stored()["theme"] == theme.LIGHT)
    threads = []
    for answer, text in ((True, "Aviso enviado"), (None, "não aceitou"), (False, "instale")):
        monkeypatch.setattr(module, "notify_completion", lambda *a, r=answer: threads.append(threading.get_ident()) or r)
        page.test.click()
        until(lambda: text in page.notice.text() and page.test.isEnabled())
    assert threading.get_ident() not in threads


@pytest.fixture
def memory(monkeypatch):
    """Biblioteca com 1, 2 e 3; memória com 3, 8 e 9 (o 9 só projetado)."""
    from core import rag_bridge as rag
    calls = []
    for name, value in (("ensure_memory_base", {}), ("app_text_transcription_ids", {1, 2, 3}),
                        ("rag_indexed_transcription_ids", {3, 8}), ("projected_transcription_ids", {3, 9}),
                        ("health", {"ok": True}), ("stats", {"documents": 2, "chunks": 7}), ("process_queue", {})):
        monkeypatch.setattr(rag, name, lambda *a, v=value, **k: v)
    monkeypatch.setattr(rag, "index_transcription", lambda tid: calls.append(("index", tid)) or {"status": "indexed"})
    monkeypatch.setattr(rag, "forget_transcription", lambda tid: calls.append(("forget", tid)) or {"status": "forgotten"})
    return rag, calls


def test_memory_check_sync_prune_and_reindex(page, memory, monkeypatch):
    rag, calls = memory
    check, sync, reindex, prune = page.memory_buttons
    notice = page.memory_notice
    check.click()
    assert not prune.isEnabled() and not page.restore.isEnabled()
    until(lambda: "Transcrições: 2. Trechos: 7" in notice.text() and check.isEnabled())
    sync.click()
    until(lambda: "atualizados: 3" in notice.text())
    assert calls == [("index", 1), ("index", 2), ("forget", 8)]
    calls.clear()
    prune.click()
    until(lambda: calls == [("forget", 8), ("forget", 9)] and prune.isEnabled())
    calls.clear()
    reindex.click()
    dialog(page, "Cancelar")
    assert not calls
    monkeypatch.setattr(rag, "index_transcription", lambda tid: {"status": "error", "error": "Ollama desligado"})
    reindex.click()
    dialog(page, "Reindexar")
    until(lambda: "Falhas: 3 de 3. Ollama desligado" in notice.text())
    from config import Config
    assert len(list(Config().backups_dir.glob("*.db"))) == 1
    monkeypatch.setattr(rag, "health", lambda: {"ok": False, "error": "sem programa"})
    check.click()
    until(lambda: "sem programa" in notice.text())
    page.fields["rag_embedding_model"].setText("outro")
    check.click()
    assert "Salve as mudanças" in notice.text()


@pytest.mark.parametrize("close", [False, True])
def test_long_memory_task_stops_after_the_current_item(page, memory, monkeypatch, close):
    rag, calls = memory
    started, release = threading.Event(), threading.Event()

    def slow(tid):
        calls.append(tid)
        started.set()
        release.wait(5)
        return {"status": "indexed"}

    monkeypatch.setattr(rag, "index_transcription", slow)
    page.memory_buttons[1].click()
    until(started.is_set)
    if close:
        page.window_.close()
        until(lambda: page.window_._exiting)
    else:
        until(lambda: "1 de 3" in page.memory_notice.text())
        page.stop.click()
    release.set()
    if close:
        until(lambda: page.window_._finished)
    else:
        until(lambda: page.memory_notice.text() == "Parado em 1 de 3." and page.stop.isHidden())
    assert calls == [1]


def test_backup_and_restore_from_the_page(page, tmp_path):
    settings.save_settings({"ollama_model": "antigo", "theme": "Dark (Custom)"})
    page.make_backup(str(tmp_path / "copias"))
    until(lambda: "Backup conferido" in page.backup_notice.text())
    backup = next((tmp_path / "copias").glob("*.db"))
    settings.save_settings({"ollama_model": "atual", "theme": "Light (Custom)"})
    page.fields["ollama_url"].setText("http://pendente")
    page.ask_restore(str(backup))
    dialog(page, "Cancelar")
    assert stored()["ollama_model"] == "atual"
    page.ask_restore(str(backup))
    dialog(page, "Restaurar")
    until(lambda: "Backup restaurado" in page.backup_notice.text())
    assert stored()["ollama_model"] == page.fields["ollama_model"].text() == "antigo"
    assert not page.edited() and page.window_.theme == page.look.currentData() == "Dark (Custom)"


def test_restore_refusal_and_damaged_database(page, tmp_path, monkeypatch):
    other = tmp_path / "outro.db"
    other.write_text("texto")
    page.run_restore(str(other))
    until(lambda: "não é um backup do aplicativo" in page.backup_notice.text())
    asked = []

    def damaged(path, *, allow_corrupt_destination):
        asked.append(allow_corrupt_destination)
        if not allow_corrupt_destination:
            raise settings.CorruptDatabaseError("danificado")
        return "copia.db"

    monkeypatch.setattr(settings, "restore_keeping_copy", damaged)
    page.run_restore("x")
    dialog(page, "Restaurar")
    until(lambda: "copia.db" in page.backup_notice.text())
    assert asked == [False, True]


def test_smallest_window_names_and_file_choice(page, qt_app):
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QFileDialog, QLineEdit
    page.window_.resize(1000, 650)
    page.more.click()
    qt_app.processEvents()
    width = page.scroll.viewport().width()
    assert page.scroll.widget().width() <= width
    for widget in [w for kind in (QAbstractButton, QComboBox, QLineEdit) for w in page.findChildren(kind)]:
        if widget.isVisible():
            assert widget.accessibleName()
            if page.scroll.widget().isAncestorOf(widget):
                assert widget.mapTo(page.scroll.widget(), widget.rect().topRight()).x() <= width
    page._browse(page.fields["whisper_model"], "Modelo", ["Modelo (*.bin)"], False)
    box = page.findChild(QFileDialog)
    box.fileSelected.emit("/m/novo.bin")
    assert page.fields["whisper_model"].text() == "/m/novo.bin"
    box.close()


def test_output_folder_opens_or_explains_why_not(page, monkeypatch, tmp_path):
    from gui_qt.pages import new_transcription as module
    from PySide6.QtWidgets import QPushButton
    opened = []
    monkeypatch.setattr(module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or len(opened) == 1)
    folder = tmp_path / "saída com espaço"
    page.fields["output_dir"].setText(str(folder))
    button = next(b for b in page.findChildren(QPushButton) if b.accessibleName() == "Abrir a pasta de saída")
    button.click()
    until(lambda: "ainda não existe" in page.notice.text())
    assert not opened
    folder.mkdir()
    button.click()
    until(lambda: opened == [str(folder)])
    button.click()
    until(lambda: "Nenhum aplicativo" in page.notice.text())
