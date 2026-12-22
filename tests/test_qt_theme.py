import threading

from test_qt_shell import isolated_python, qt_app, until, window_factory


def test_theme_immediate_ordered_and_saved_on_close(window_factory, monkeypatch):
    from gui_qt import theme, window
    release = threading.Event()
    saved = []

    def load(*args):
        release.wait(3)
        return theme.LIGHT

    def save(values):
        saved.append((values, threading.get_ident()))

    monkeypatch.setattr(window.settings, "get_setting_value", load)
    monkeypatch.setattr(window.settings, "save_settings", save)
    win = window_factory(wait=False)
    light = win.styleSheet()
    win.toggle.click()
    assert win.theme == theme.DARK and light != win.styleSheet()
    win.toggle.click()
    win.toggle.click()
    release.set()
    win.close()
    until(lambda: win._finished)
    assert win.theme == theme.DARK
    assert [entry["theme"] for entry, _ in saved] == [theme.DARK, theme.LIGHT, theme.DARK]
    assert all(t != threading.get_ident() for _, t in saved)


def test_theme_roundtrip_with_settings(qt_app, tmp_path):
    isolated_python(tmp_path, """
from gui_qt.window import QApplication, MainWindow, APP_ID, theme
from PySide6.QtCore import QTimer
app = QApplication([APP_ID])
for expected in (theme.LIGHT, theme.DARK):
    win = MainWindow()
    seen = []
    def started():
        seen.append(win.theme)
        if expected == theme.LIGHT:
            win.toggle.click()
        win.close()
    win.ready.connect(started)
    win.show()
    timer = QTimer()
    timer.timeout.connect(app.quit)
    timer.start(5000)
    app.exec()
    timer.stop()
    assert win._finished and seen == [expected], seen
""")
