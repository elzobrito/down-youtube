"""Comparação lado a lado aberta pelo Leitor (QT-13), com banco isolado."""

from test_qt_library import dialog, execute, idle, ids, library_page, press, rows
from test_qt_reader import compared, effective, show
from test_qt_accessibility import settle
from test_qt_shell import qt_app, until, window_factory

HEARD = "Hoje a gente fala de banco de dados. Depois vem a prova."
CAPTION = "hoje a gente fala de um banco de dado depois vem a prova"


def setup_texts(active, other, heard=HEARD, caption=CAPTION):
    execute(("UPDATE transcriptions SET full_text=? WHERE id=?", (heard, active)),
            ("UPDATE transcriptions SET full_text=?, source_kind='caption_auto' WHERE id=?", (caption, other)))


def reread(page, tid):
    page.reader.open(tid)
    until(lambda: page.reader.detail)


def start(compared, texts=(HEARD, CAPTION), **options):
    page, active, other = compared(**options)
    setup_texts(active, other, *texts)
    reread(page, active)
    page.reader.side.click()
    until(lambda: page.compare.data)
    return page, page.compare, active, other


def marked(compare):
    return [mark.cursor.selectedText() for mark in compare.text.extraSelections()]


def test_two_texts_side_by_side_with_marked_differences(compared):
    page, compare, active, other = start(compared)
    assert page.deck.currentWidget() is compare and page.window_.focusWidget() is compare.back
    assert compare.names[0].text().startswith(f"Whisper nº {active} · 12 palavras · em uso")
    assert compare.names[1].text() == f"Legenda automática nº {other} · 13 palavras"
    assert [button.isVisible() for button in compare.use] == [False, True]
    assert compare.summary.text().startswith("88,0% das palavras são iguais") and compare.count.text() == "2 diferenças"
    compare.next.click()
    assert compare.count.text() == "1 de 2" and marked(compare) == ["um"]
    compare.next.click()
    assert compare.count.text() == "2 de 2" and marked(compare) == ["dados.", "dado"]
    compare.next.click()
    assert compare.count.text() == "1 de 2"
    compare.previous.click()
    assert compare.count.text() == "2 de 2"
    page.window_.toggle_theme()
    assert marked(compare) == ["dados.", "dado"]  # a posição sobrevive à troca de tema


def test_comparing_only_reads_and_back_returns_to_the_text(compared):
    def snapshot():
        return [rows(f"SELECT * FROM {table}") for table in ("transcriptions", "rag_index_jobs", "videos", "history")]

    page, active, other = compared()
    setup_texts(active, other)
    before = snapshot()
    page.reader.side.click()
    until(lambda: page.compare.data)
    page.compare.next.click()
    page.compare.back.click()
    assert page.deck.currentWidget() is page.reader and page.window_.focusWidget() is page.reader.side
    assert snapshot() == before


def test_using_the_other_text_switches_the_active_version(compared):
    page, compare, active, other = start(compared)
    compare.use[1].click()
    until(lambda: effective() == [(other,)] and page.reader.detail and page.reader.detail["id"] == other)
    idle(page)
    assert page.deck.currentWidget() is page.reader and other in ids(page) and active not in ids(page)
    assert page.notice.text() == "Versão ativa trocada."
    page.reader.side.click()
    until(lambda: page.compare.data)
    assert page.compare.names[0].text().startswith("Legenda automática")  # a em uso vem primeiro


def test_an_approved_revision_is_announced_and_asked_about(compared):
    page, compare, active, other = start(compared, revised=True)
    assert "sem a revisão da IA" in compare.names[0].text()
    compare.use[1].click()
    dialog(page)
    assert effective() == [(active,)]
    press(page, "Usar esta versão")
    until(lambda: effective() == [(other,)])


def test_a_version_deleted_elsewhere_returns_to_the_list(compared):
    from app import library
    page, active, other = compared()
    library.delete_version(other)
    page.reader.side.click()
    until(lambda: page.deck.currentWidget() is page.browser)
    assert "mudou" in page.notice.text()


def test_failure_can_be_retried(compared, monkeypatch):
    from app import comparison
    page, active, other = compared()
    real = comparison.open_comparison
    monkeypatch.setattr(comparison, "open_comparison", lambda *_: 1 / 0)
    page.reader.side.click()
    until(lambda: page.compare.retry.isVisible())
    assert not page.compare.next.isEnabled()
    monkeypatch.setattr(comparison, "open_comparison", real)
    page.compare.retry.click()
    until(lambda: page.compare.data)
    assert not page.compare.retry.isVisible()


def test_equal_words_say_so_and_text_is_never_html(compared):
    page, compare, *_ = start(compared, ("Veja <b>isto</b> agora.", "veja <b>isto</b> agora"))
    assert compare.summary.text() == "As palavras são as mesmas nos dois textos."
    assert not compare.next.isEnabled() and "<b>isto</b>" in compare.text.toPlainText()


def test_everything_fits_at_the_smallest_size(compared):
    page, compare, *_ = start(compared, ("palavra comprida " * 900 + "x" * 400, "palavra curta " * 900))
    win = page.window_
    win.resize(win.minimumSize())
    until(lambda: win.size() == win.minimumSize())
    settle(win)
    for widget in (compare.back, compare.count, compare.previous, compare.next, compare.use[1], *compare.names):
        corner = widget.mapTo(compare, widget.rect().bottomRight())
        assert widget.isVisible() and compare.rect().contains(corner), (widget.accessibleName(), corner, compare.size())
    until(lambda: compare.text.document().size().width() <= compare.text.viewport().width())


def test_texts_in_different_languages_are_announced(compared):
    page, active, other = compared()
    execute(("UPDATE transcriptions SET language='en' WHERE id=?", (other,)))
    reread(page, active)
    page.reader.side.click()
    until(lambda: page.compare.data)
    assert "idiomas diferentes" in page.compare.summary.text()
