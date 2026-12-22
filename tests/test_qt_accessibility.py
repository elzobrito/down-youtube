"""Acessibilidade das seis telas reais: nomes, dicas, teclado, foco, contraste e tamanhos."""

from collections import Counter
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app import settings
from test_qt_shell import SKIP, qt_app, until, window_factory

PAGES = ("new_transcription", "convert", "queue", "library", "history", "settings")
SIZES = ((1000, 650), (1366, 768), (1920, 1080))
SAVE = settings.save_settings


@pytest.fixture
def window(window_factory, monkeypatch):
    from config import Config
    from database import init_database
    from gui_qt import navigation
    from test_qt_library import seed

    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    init_database()
    win = window_factory(navigation.PAGES)
    monkeypatch.setattr(settings, "save_settings", SAVE)
    seed(3)
    yield win
    win.close()
    until(lambda: win._finished)
    Config._instance = None


def show(win, name):
    page = win.navigate(name)
    if name == "settings":
        until(lambda: page._stored is not None)
        if not page.more.isChecked():
            page.more.click()
    if name == "library":
        until(lambda: page.model.rowCount() and not page._loading)
    settle(win)
    return page


def settle(win):
    from PySide6.QtTest import QTest
    until(lambda: not win.bridge._pending, 10)
    QTest.qWait(20)


def controls(page):
    from PySide6.QtWidgets import QAbstractButton, QAbstractItemView, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit
    kinds = (QAbstractButton, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QAbstractItemView)
    found = [w for kind in kinds for w in page.findChildren(kind)]
    return [w for w in found if w.isVisible() and not w.objectName().startswith("qt_")]


def tag(widget):
    text = getattr(widget, "text", lambda: "")()
    return f"{type(widget).__name__} {widget.objectName()!r} {widget.accessibleName() or text!r}"


@pytest.mark.parametrize("name", PAGES)
def test_every_control_has_a_name_and_buttons_say_what_they_do(window, name):
    from PySide6.QtWidgets import QAbstractButton, QCheckBox
    page = show(window, name)
    found = controls(page)
    assert found
    assert not [tag(w) for w in found if not w.accessibleName()]
    # O texto de uma caixa de marcar já é a explicação; um botão curto precisa da dica.
    assert not [tag(w) for w in found
                if isinstance(w, QAbstractButton) and not isinstance(w, QCheckBox) and not w.toolTip()]


@pytest.mark.parametrize("name", PAGES)
def test_keyboard_reaches_every_control_and_focus_is_seen(window, name):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from gui_qt.theme import DARK, LIGHT
    window.resize(1366, 900)
    page = show(window, name)
    wanted = {w for w in controls(page) if w.isEnabled()}
    window.activateWindow()
    window.buttons[name].setFocus()
    until(window.buttons[name].hasFocus)
    reached = set()
    for _ in range(3 * len(wanted) + 40):
        focused = QApplication.focusWidget()
        # Em um campo de várias linhas o Tab pertence ao texto; Ctrl+Tab sai dele.
        inside = getattr(focused, "tabChangesFocus", lambda: True)()
        QTest.keyClick(focused, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier if inside
                       else Qt.KeyboardModifier.ControlModifier)
        assert QApplication.focusWidget(), f"O foco sumiu depois de {tag(focused)}"
        reached.add(QApplication.focusWidget())
    assert not [tag(w) for w in wanted - reached]
    for value in (LIGHT, DARK):
        window.apply_theme(value)
        for widget in wanted:
            window.buttons[name].setFocus()
            QApplication.processEvents()
            if not widget.isVisible():
                continue
            plain = widget.grab().toImage()
            widget.setFocus(Qt.FocusReason.TabFocusReason)
            assert widget.hasFocus(), tag(widget)
            assert widget.grab().toImage() != plain, (value, tag(widget))


def luminance(pixel):
    def linear(value):
        value /= 255
        return value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
    return sum(k * linear(pixel >> shift & 255) for k, shift in ((.2126, 16), (.7152, 8), (.0722, 0)))


def contrast(image, box):
    """Do fundo (a cor mais comum) à letra (a cor mais distante dele), nos pixels desenhados."""
    box = box.intersected(image.rect())
    colors = Counter(image.pixel(x, y) & 0xffffff for x in range(box.left(), box.right() + 1)
                     for y in range(box.top(), box.bottom() + 1))
    back = luminance(colors.most_common(1)[0][0])
    return max((max(back, tone) + .05) / (min(back, tone) + .05) for tone in map(luminance, colors))


def test_contrast_is_measured_as_the_standard_defines(qt_app):
    from PySide6.QtGui import QColor, QImage
    image = QImage(10, 10, QImage.Format.Format_RGB32)
    for back, ink, expected in (("#ffffff", "#000000", 21), ("#ffffff", "#767676", 4.54), ("#101c1e", "#101c1e", 1)):
        image.fill(QColor(back))
        image.setPixelColor(3, 3, QColor(ink))
        assert contrast(image, image.rect()) == pytest.approx(expected, abs=.01)


@pytest.mark.parametrize("name", PAGES)
def test_text_contrast_in_both_themes(window, name):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QLabel, QLineEdit
    from gui_qt.theme import DARK, LIGHT
    window.resize(1366, 1080)
    page = show(window, name)
    weak = []
    for value in (LIGHT, DARK):
        window.apply_theme(value)
        QApplication.processEvents()
        area = window.centralWidget()
        image = area.grab().toImage()
        measured = 0
        for kind in (QLabel, QAbstractButton, QComboBox, QLineEdit):
            for widget in [*window.findChildren(kind)]:
                text = widget.currentText() if kind is QComboBox else widget.text()
                shown = widget.visibleRegion().boundingRect()
                # A norma isenta controles desligados.
                if not text.strip() or not widget.isEnabled() or shown.height() < 14 or shown.width() < 20:
                    continue
                inner = shown.adjusted(4, 4, -4, -4)  # sem a borda, que não é texto
                ratio = contrast(image, QRect(widget.mapTo(area, inner.topLeft()), inner.size()))
                measured += 1
                if ratio < 4.5:
                    weak.append(f"{value} {tag(widget)} {ratio:.2f}")
        assert measured >= 8
    assert not weak


def overflow(page):
    """Controles que passam da área da tela ou ficaram menores que o próprio texto."""
    from PySide6.QtWidgets import QAbstractButton, QScrollArea
    bad = []
    for widget in controls(page):
        area = widget.parentWidget()
        while area is not page and not (isinstance(area.parentWidget(), QScrollArea) or area.parentWidget() is None
                                        or isinstance(area.parentWidget().parentWidget(), QScrollArea)):
            area = area.parentWidget()
        left = widget.mapTo(area, widget.rect().topLeft()).x()
        if left < 0 or left + widget.width() > area.width():
            bad.append(f"fora da tela: {tag(widget)}")
        if isinstance(widget, QAbstractButton) and widget.width() < widget.minimumSizeHint().width():
            bad.append(f"texto cortado: {tag(widget)}")
    return bad


@pytest.mark.parametrize("name", PAGES)
def test_everything_fits_in_the_three_sizes(window, name, qt_app):
    from PySide6.QtWidgets import QScrollArea
    page = show(window, name)
    expected = float(os.environ.get("QT_SCALE_FACTOR", 1))
    assert window.devicePixelRatioF() == pytest.approx(expected)
    for size in SIZES:
        window.resize(*size)
        settle(window)
        assert (window.width(), window.height()) == size
        assert not overflow(page), size
        for area in page.findChildren(QScrollArea):
            if area.isVisible() and area.widget():
                assert area.widget().width() <= area.viewport().width(), size


@pytest.mark.skipif("QT_SCALE_FACTOR" in os.environ, reason="Já é a medida dentro da escala")
@pytest.mark.parametrize("scale", ["1.25", "1.5", "2"])
def test_everything_fits_when_the_screen_is_scaled(qt_app, tmp_path, scale):
    """A escala só é lida quando o programa abre: cada uma roda em outro processo."""
    env = dict(os.environ, QT_SCALE_FACTOR=scale, QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
    found = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'escala'}",
         str(Path(__file__)), "-k", "fits_in_the_three_sizes"],
        cwd=Path(__file__).resolve().parents[1], env=env, text=True, capture_output=True, timeout=120)
    assert found.returncode == 0 and f"{len(PAGES)} passed" in found.stdout, found.stdout[-3000:]
