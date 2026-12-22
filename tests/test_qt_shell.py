"""Base da janela e utilitários comuns aos testes sem pytest-qt."""

import ast
from dataclasses import replace
import gc
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKIP = "Interface Qt opcional requer PySide6-Essentials"


def isolated_python(tmp_path, source):
    env = dict(os.environ, HOME=str(tmp_path), YT_TRANSCRIBER_DATA_DIR=str(tmp_path / "data"),
               QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-c", source], cwd=ROOT, env=env,
                            text=True, capture_output=True, timeout=25)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error calling Python override" not in result.stderr
    return result


def test_optional_qt_entrypoint(tmp_path):
    result = isolated_python(tmp_path, """
import sys
from unittest.mock import patch
class NoQt:
    def find_spec(self, name, *args):
        if name == 'PySide6':
            raise ModuleNotFoundError(name, name=name)
sys.meta_path.insert(0, NoQt())
import main, api.main, cli.main, gui.app
with patch.object(gui.app, 'run') as run, patch.object(main, 'run_cli', return_value=7):
    sys.argv = ['main.py', '--antiga']
    assert main.main() == 0
    run.assert_called_once_with()
    sys.argv = ['main.py', 'entrada']
    assert main.main() == 7
    assert 'gui_qt.window' not in sys.modules
    sys.argv = ['main.py', '--qt']
    assert main.main() == 2 and run.call_count == 1
    sys.argv = ['main.py']  # sem PySide6 o padrão avisa e abre a anterior
    assert main.main() == 0 and run.call_count == 2
""")
    lines = result.stderr.splitlines()
    assert len(lines) == 2 and all("PySide6" in line and "requirements.txt" in line for line in lines)
    assert "anterior" not in lines[0] and "anterior" in lines[1]


def test_new_interface_is_the_default(tmp_path):
    pytest.importorskip("PySide6", reason=SKIP)
    isolated_python(tmp_path, """
import sys
from unittest.mock import patch
import main, gui_qt.window as window
with patch.object(window, 'run', return_value=0) as run:
    for extra in ([], ['--qt']):
        sys.argv = ['main.py', *extra]
        assert main.main() == 0
    assert run.call_count == 2
    assert 'tkinter' not in sys.modules
    for extra in (['--antiga', 'entrada'], ['--qt', '--antiga']):
        sys.argv = ['main.py', *extra]
        try:
            main.main()
        except SystemExit as stop:
            assert stop.code == 2
        else:
            raise AssertionError(extra)
    assert run.call_count == 2
""")


def test_import_boundaries():
    forbidden = {"database", "tkinter", "sqlite3", "requests", "urllib", "httpx",
                 "socket", "subprocess", "QtNetwork", "QProcess", "QtSql"}
    for path in (ROOT / "gui_qt").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                for name in names:
                    assert not forbidden.intersection(name.split(".")), (path, name)


def until(predicate, timeout=5):
    from PySide6.QtTest import QTest
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "Evento do Qt não recebido"
        QTest.qWait(5)


@pytest.fixture(scope="session")
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6", reason=SKIP)
    from gui_qt.window import QApplication, create_application
    app = QApplication.instance() or create_application()
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window_factory(qt_app, monkeypatch, tmp_path):
    from gui_qt import window
    from gui_qt.bridge import Bridge
    from PySide6.QtCore import QCoreApplication, QEvent
    if "tkinter" in sys.modules:
        # Restos dos testes da outra interface: recolhidos por uma tarefa da ponte, o Tkinter
        # trava essa tarefa e derruba o processo. Aqui é a thread principal.
        gc.collect()
    monkeypatch.setenv("YT_TRANSCRIBER_DATA_DIR", str(tmp_path / "data"))
    from config import Config
    monkeypatch.setattr(Config, "_instance", None)  # a pasta deste teste não passa para os seguintes
    windows = []
    calls = []

    def stub(module, name, value=None):
        def record(*args, **kwargs):
            calls.append((name, args, kwargs, threading.get_ident()))
            return value
        monkeypatch.setattr(module, name, record)

    stub(window.interactions, "register_handler")
    stub(window.interactions, "unregister_handler")
    stub(window.jobs, "start_worker_loop")
    stub(window.jobs, "shutdown_worker_for_exit", True)
    stub(window.jobs, "has_active_work", False)
    stub(window.settings, "get_setting_value", window.theme.LIGHT)
    stub(window.settings, "save_settings")

    # Estes testes são da janela: as telas que consultam o banco ao abrir têm os próprios
    # testes e entram só quando pedidas em pages.
    idle = [replace(p, factory=lambda w: None) if p.name in ("new_transcription", "queue", "history") else p
            for p in window.navigation.PAGES]

    def create(pages=None, wait=True):
        win = window.MainWindow(idle if pages is None else pages)
        windows.append(win)
        win.calls = calls
        started = []
        win.ready.connect(lambda: started.append(True))
        win.show()
        win.activateWindow()
        if wait:
            until(lambda: started)
        qt_app.processEvents()
        return win

    yield create
    for win in windows:
        if not win._finished:
            stub(window.jobs, "has_active_work", False)
            win.close()
            until(lambda: win._finished)
        bridges = win.findChildren(Bridge)
        assert win.bridge in bridges and win._lifecycle in bridges
        for bridge in bridges:
            assert not bridge._pending and bridge._pool.activeThreadCount() == 0
        win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(c[3] != threading.get_ident() for c in calls)


def test_shell_geometry_identity_accessibility_and_about(window_factory, qt_app):
    from gui_qt.window import APP_ID, TITLE, QMessageBox, QPushButton
    from gui_qt.theme import DARK, LIGHT
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtTest import QTest
    from gui.window_geometry import calculate_initial_geometry
    win = window_factory()
    assert [c[0] for c in win.calls[:3]] == [
        "get_setting_value", "register_handler", "start_worker_loop"]
    assert win.minimumSize() == QSize(1000, 650)
    screen = win.screen().availableGeometry()
    target = calculate_initial_geometry(screen.width(), screen.height()).split("+")[0]
    assert win.size() == QSize(*map(int, target.split("x"))).expandedTo(win.minimumSize())
    assert qt_app.desktopFileName() == APP_ID and win.windowTitle() == TITLE
    assert not win.windowIcon().isNull()
    for value in (DARK, LIGHT):
        win.apply_theme(value)
        for width, height in ((1000, 650), (1366, 768), (1920, 1080)):
            win.resize(width, height)
            qt_app.processEvents()
            assert win.size() == QSize(width, height)
            for button in [*win.buttons.values(), win.toggle]:
                assert button.isVisible()
                assert button.accessibleName() and button.toolTip()
                assert button.focusPolicy() & Qt.FocusPolicy.TabFocus
                assert button.width() >= button.sizeHint().width()
                assert button.parentWidget().rect().contains(button.geometry())
    for name, button in win.buttons.items():
        button.setFocus()
        QTest.keyClick(button, Qt.Key.Key_Space)
        assert win.stack.currentWidget() == win.views[name]
        assert button.isChecked() and button.hasFocus()
    win.navigate("settings")
    win.findChild(QPushButton, "about").click()
    dialog = win.findChild(QMessageBox)
    assert dialog.isVisible() and TITLE in dialog.text()
    dialog.accept()


def test_registered_page_and_queue_hooks(window_factory, monkeypatch):
    from gui_qt import navigation, window
    from PySide6.QtWidgets import QLabel
    from dataclasses import replace

    class Fake(QLabel):
        def import_list(self):
            self.setText("lista")

        def open_output_folder(self):
            self.setText("pasta")

    pages = [replace(p, factory=lambda w: Fake()) if p.name == "queue" else p
             for p in navigation.PAGES]
    pages.append(navigation.Page("fake", "Teste", "library", lambda w: Fake("extra")))
    win = window_factory(pages)
    win.buttons["fake"].click()
    assert win.stack.currentWidget().text() == "extra"
    win.import_list()
    view = win.stack.currentWidget()
    assert view.text() == "lista"
    win.open_output_folder()
    assert view.text() == "pasta"
    win.active_job_id = "ocupado"
    results = []
    monkeypatch.setattr(window.queue, "add_item", lambda value, status: (value, status, threading.get_ident()))
    win.enqueue(view, "entrada", status="queued").result.connect(results.append)
    until(lambda: results)
    assert results[0][:2] == ("entrada", "queued")
    assert results[0][2] != threading.get_ident()


def test_ordered_stream_result_error_and_threads(window_factory):
    win = window_factory()
    values, threads = [], []

    def service(stop, publish):
        threads.append(threading.get_ident())
        value = {}
        for i in range(10):
            value["number"] = i
            publish(value)
        return 10

    def collect(value):
        threads.append(threading.get_ident())
        values.append(value)

    request = win.bridge.submit(win, service)
    request.progress.connect(lambda obj: collect(obj["number"]))
    request.result.connect(collect)
    until(lambda: len(values) == 11)
    assert values == list(range(11))
    win.bridge.submit(win, lambda *_: 1 / 0).error.connect(collect)
    until(lambda: len(values) == 12)
    assert isinstance(values[-1], ZeroDivisionError)
    assert threads[0] != threading.get_ident()
    assert set(threads[1:]) == {threading.get_ident()}


@pytest.mark.parametrize("reason", ["cancel", "replace", "close", "destroy"])
def test_late_replies_and_cancellation(window_factory, reason):
    from PySide6.QtWidgets import QWidget
    from PySide6.QtCore import QCoreApplication, QEvent
    win = window_factory()
    owner = QWidget()
    owner.show()
    started, stopped = threading.Event(), threading.Event()
    results, cancelled = [], []

    def old(stop, publish):
        publish("antigo")
        started.set()
        if stop.wait(3):
            stopped.set()
        raise RuntimeError("tardio")

    req = win.bridge.submit(owner, old, key="query")
    for signal in (req.result, req.progress, req.error):
        signal.connect(results.append)
    req.cancelled.connect(lambda: cancelled.append(True))
    assert started.wait(2)
    if reason == "cancel":
        req.cancel()
    elif reason == "replace":
        win.bridge.submit(owner, lambda *_: "novo", key="query").result.connect(results.append)
    elif reason == "close":
        owner.close()
    else:
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    until(lambda: not win.bridge._pending)
    assert stopped.is_set() and cancelled == [True]
    assert results == (["novo"] if reason == "replace" else [])
    if reason != "destroy":
        owner.close()


def _launch_qt(tmp_path, case):
    """Exerce o ponto de entrada real, inclusive o código de saída do Qt."""
    import json
    import main

    env = dict(os.environ, HOME=str(tmp_path), QT_QPA_PLATFORM="offscreen",
               YT_TRANSCRIBER_DATA_DIR=str(tmp_path / "data"), PYTHONDONTWRITEBYTECODE="1")
    if case == "legacy":
        env.pop("YT_TRANSCRIBER_DATA_DIR")
    result = subprocess.run([sys.executable, "-c", _STARTUP_PROBE, case],
                            cwd=Path(main.__file__).resolve().parent,
                            env=env, text=True, capture_output=True, timeout=15)
    assert "Error calling Python override" not in result.stderr
    assert result.stdout.strip(), result.stderr
    return result.returncode, json.loads(result.stdout.splitlines()[-1])


_STARTUP_PROBE = """
import hashlib, json, sqlite3, sys, threading
from datetime import datetime
from pathlib import Path
import config, database, main
from gui_qt import window as qt
from PySide6.QtCore import QTimer

case = sys.argv[1]
legacy = Path.home() / '.youtube_transcriber'
if case == 'legacy':
    legacy.mkdir()
    (legacy / 'youtube_transcriber.db').write_bytes(b'antigo')
    (legacy / 'youtube_transcriber.db-wal').write_bytes(b'wal')
    (legacy / 'youtube_rag.sqlite').write_bytes(b'memoria')
elif case == 'blocked':
    with sqlite3.connect(config.Config().db_path) as db:
        db.execute('PRAGMA user_version=1')
        db.execute('CREATE TABLE jobs(id TEXT, status TEXT, heartbeat_at TEXT)')
        db.execute('INSERT INTO jobs VALUES (?, ?, ?)', ('id', 'running', datetime.now().isoformat()))
    db.close()
elif case == 'readonly':
    database.init_database()
    with sqlite3.connect(config.Config().db_path) as db:
        db.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES('min_writer_schema','9999')")
    db.close()

def hashes():
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in Path.home().rglob('*') if p.is_file() and (legacy in p.parents or p.name.endswith('.db'))}

before = hashes()
expected = ''
if case == 'legacy':
    expected = config._format_legacy_migration_message(legacy, legacy / 'v2')
elif case == 'blocked':
    expected = 'Não é possível migrar o banco de dados enquanto há um trabalho em execução com heartbeat válido.'
elif case == 'readonly':
    expected = (f'Banco de dados exige versão mínima de escrita 9999, mas este aplicativo suporta até a versão '
                f'{database.SCHEMA_VERSION}. O banco foi aberto somente para leitura; atualize o aplicativo para gravar.')
elif case == 'unexpected':
    expected = 'Falha inesperada' + chr(10) + 'segunda linha'

events, dialogs = [], []
waiting, release = threading.Event(), threading.Event()
original_load = qt.settings.get_setting_value
original_validate = database.ensure_database_ready

def load(*args):
    if case == 'unexpected':
        raise RuntimeError(expected)
    return original_load(*args)

def validate(*args, **kwargs):
    if case == 'slow':
        assert threading.current_thread() is not threading.main_thread()
        waiting.set()
        assert release.wait(3)
    return original_validate(*args, **kwargs)

database.ensure_database_ready = qt.settings.ensure_database_ready = validate
qt.settings.get_setting_value = load
qt.interactions.register_handler = lambda handler: events.append('register')
qt.jobs.start_worker_loop = lambda: events.append('worker')
qt.jobs.shutdown_worker_for_exit = lambda *args: True
real_create = qt.create_application
def create():
    app = real_create()
    def tick():
        if waiting.is_set() and not release.is_set():
            events.append('tick')
            release.set()
        for w in app.topLevelWidgets():
            if not w.isVisible():
                continue
            if isinstance(w, qt.QMessageBox):
                dialogs.append([w.windowTitle(), w.text()])
                if w.button(w.StandardButton.Yes):
                    w.button(w.StandardButton.Yes).click()
                else:
                    w.accept()
            elif isinstance(w, qt.MainWindow):
                if 'shown' not in events:
                    events.append('shown')
                if dialogs or 'worker' in events:
                    w.close()
    timer = QTimer(app)
    timer.timeout.connect(tick)
    timer.start(10)
    QTimer.singleShot(7000, lambda: app.exit(99))
    return app

qt.create_application = create
sys.argv = ['main.py', '--qt']
code = main.main()
print(json.dumps(dict(events=events, dialogs=dialogs, expected=expected,
                      unchanged=bool(before) and before == hashes(), v2=(legacy/'v2').exists())))
sys.exit(code)
"""


@pytest.mark.parametrize("case,title", [
    ("legacy", "Preparação de dados necessária"),
    ("blocked", "Migração do banco bloqueada"),
    ("readonly", "Banco em modo somente leitura"),
    ("unexpected", "Erro ao iniciar o aplicativo"),
])
def test_defect_startup_failure_exits_without_worker(qt_app, tmp_path, case, title):
    code, state = _launch_qt(tmp_path, case)
    if case != "unexpected":
        assert state["unchanged"] and not state["v2"]
    assert code == (1 if case == "unexpected" else 2), state
    assert state["dialogs"] == [[title, state["expected"]]]
    assert state["events"] == []


def test_control_slow_startup_keeps_event_loop_alive(qt_app, tmp_path):
    code, state = _launch_qt(tmp_path, "slow")
    assert code == 0 and state["dialogs"] == []
    assert "shown" in state["events"]
    assert state["events"].index("tick") < state["events"].index("worker")
    assert state["events"].index("register") < state["events"].index("worker")
