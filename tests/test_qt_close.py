import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_qt_shell import isolated_python, qt_app, until, window_factory


def test_close_confirm_refuse_then_cancel(window_factory, monkeypatch):
    from gui_qt import window
    box = window.QMessageBox
    monkeypatch.setattr(window.jobs, "has_active_work", lambda: True)
    win = window_factory()
    win.active_job_id = "tarefa"
    started, cancelled = threading.Event(), threading.Event()
    results = []

    def service(stop, publish):
        started.set()
        if stop.wait(4):
            cancelled.set()
        return "tardio"

    win.bridge.submit(win.stack.currentWidget(), service).result.connect(results.append)
    until(started.is_set)
    for button in (box.StandardButton.No, box.StandardButton.Yes):
        win.close()
        win.close()
        dialogs = lambda: [b for b in win.findChildren(box) if b.isVisible()]
        until(dialogs)
        assert len(dialogs()) == 1
        dialogs()[0].button(button).click()
        if button == box.StandardButton.No:
            assert win.isVisible() and not cancelled.is_set()
            assert not any(c[0] == "shutdown_worker_for_exit" for c in win.calls)
    until(lambda: win._finished)
    assert cancelled.is_set() and not results
    assert [c[1] for c in win.calls if c[0] == "shutdown_worker_for_exit"] == [("tarefa",)]


def test_shutdown_retry_without_blocking_events(window_factory, monkeypatch):
    from gui_qt import window
    from PySide6.QtCore import QTimer
    release = threading.Event()
    entered = threading.Event()

    def shutdown(job_id):
        entered.set()
        release.wait(3)
        return False

    monkeypatch.setattr(window.jobs, "shutdown_worker_for_exit", shutdown)
    win = window_factory()
    win.close()
    until(entered.is_set)
    QTimer.singleShot(0, release.set)
    until(lambda: win.findChild(window.QMessageBox))
    assert release.is_set() and win.isVisible()
    win.findChild(window.QMessageBox).accept()
    monkeypatch.setattr(window.jobs, "shutdown_worker_for_exit", lambda jid: True)
    win.close()
    until(lambda: win._finished)


def test_real_worker_interaction_and_child_shutdown(qt_app, tmp_path):
    isolated_python(tmp_path, """
import sys, threading, subprocess
from PySide6.QtCore import QTimer
from gui_qt.window import APP_ID, QApplication, MainWindow, QMessageBox, interactions, jobs
from utils.runtime_stats import new_process_group_kwargs, register_child, unregister_child
app = QApplication([APP_ID])
children, answers = [], []
def process(job):
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(18)'],
                             **new_process_group_kwargs())
    children.append(child)
    assert register_child(child)
    try:
        answer = interactions.request_interaction(
            job_id=job.id, kind='duplicate_url', title='Duplicado', message='Reprocessar?')
        answers.append(answer.reason)
        child.wait(timeout=12)
        return {'status': 'cancelled'}
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        unregister_child(child)
jobs.set_process_function(process)
jid = jobs.create_job(url="https://example.invalid", auto_start=False)
win = MainWindow()
win.active_job_id = jid
win.show()
closing = []
def tick():
    for box in win.findChildren(QMessageBox):
        if box.windowTitle() == 'Duplicado' and not closing:
            closing.append(True)
            win.close()
        elif box.windowTitle() == 'Confirmar saída' and box.isVisible():
            box.button(QMessageBox.StandardButton.Yes).click()
timer = QTimer()
timer.timeout.connect(tick)
timer.start(20)
QTimer.singleShot(16000, app.quit)
try:
    app.exec()
    assert win._finished and closing
    assert answers == ['shutdown'], answers
    assert len(children) == 1 and children[0].poll() is not None
    assert jobs.get_job(jid).status == 'cancelled'
    assert not interactions.has_handler()
    assert not [t for t in threading.enumerate() if t.name.startswith('down-youtube-job-')]
finally:
    if not win._finished:
        jobs.shutdown_worker_for_exit(jid)
""")


def _owner_request(win, owner):
    started, release = threading.Event(), threading.Event()
    events = []

    def service(stop, publish):
        started.set()
        release.wait(3)
        return "resultado"

    req = win.bridge.submit(owner, service)
    req.result.connect(events.append)
    req.cancelled.connect(lambda: events.append("cancelado"))
    until(started.is_set)
    return release, events


def _confirm(win, choice):
    from PySide6.QtWidgets import QMessageBox
    win.close()
    visible = lambda: [b for b in win.findChildren(QMessageBox) if b.isVisible()]
    until(visible)
    visible()[0].button(QMessageBox.StandardButton[choice]).click()


def test_defect_no_preserves_all_window_requests(window_factory, monkeypatch):
    from gui_qt import window
    monkeypatch.setattr(window.jobs, "has_active_work", lambda: True)
    win = window_factory()
    requests = [_owner_request(win, win) for _ in range(2)]
    _confirm(win, "No")
    for release, _ in requests:
        release.set()
    until(lambda: not win.bridge._pending)
    assert win.isVisible()
    assert [events for _, events in requests] == [["resultado"], ["resultado"]]


def test_defect_refusing_widget_keeps_request(window_factory):
    from PySide6.QtWidgets import QWidget

    class Refusing(QWidget):
        def closeEvent(self, event):
            event.ignore()

    win = window_factory()
    owner = Refusing(win)
    owner.show()
    release, events = _owner_request(win, owner)
    assert not owner.close()
    release.set()
    until(lambda: not win.bridge._pending)
    assert events == ["resultado"]


@pytest.mark.parametrize("action", ["yes", "close", "destroy"])
def test_control_accepted_exit_or_lost_owner_cancels(window_factory, monkeypatch, action):
    from gui_qt import window
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QWidget
    monkeypatch.setattr(window.jobs, "has_active_work", lambda: True)
    win = window_factory()
    owner = win if action == "yes" else QWidget(win)
    owner.show()
    release, events = _owner_request(win, owner)
    if action == "yes":
        _confirm(win, "Yes")
    elif action == "close":
        assert owner.close()
    else:
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    release.set()
    until(lambda: not win.bridge._pending)
    assert events == ["cancelado"]
    if action == "yes":
        until(lambda: win._finished)


@pytest.fixture
def prompts(window_factory, monkeypatch):
    from gui_qt import window
    manager = window.interactions.InteractionManager()
    win = window_factory()
    manager.register_handler(win.interaction.emit)
    replies, checks = [], []

    def pending():
        checks.append(threading.get_ident())
        return manager.list_pending()

    def answer(request_id, option):
        replies.append((request_id, option, threading.get_ident()))
        return manager.answer(request_id, option)

    monkeypatch.setattr(window.interactions, "list_pending_interactions", pending)
    monkeypatch.setattr(window.interactions, "answer", answer)

    def visible():
        return {box.windowTitle(): box for box in win.findChildren(window.QMessageBox) if box.isVisible()}

    with ThreadPoolExecutor(max_workers=2) as pool:
        def ask(name, timeout=5):
            future = pool.submit(manager.request, "duplicate_url", job_id=name, title=name,
                                 message="Reprocessar?", timeout_seconds=timeout)
            until(lambda: name in visible())
            return future
        try:
            yield win, manager, ask, visible, replies, checks
        finally:
            manager.shutdown()


@pytest.mark.parametrize("reason", ["cancelled", "timeout", "shutdown"])
def test_defect_expired_prompt_is_dismissed(prompts, reason):
    from PySide6.QtCore import QTimer
    win, manager, ask, visible, replies, checks = prompts
    future = ask("A", timeout=0.35 if reason == "timeout" else 5)
    if reason == "cancelled":
        manager.cancel_job("A")
    elif reason == "shutdown":
        manager.shutdown()
    until(future.done)
    assert future.result().reason == reason
    until(lambda: "A" not in visible(), timeout=1)
    assert checks and threading.get_ident() not in checks
    assert not replies
    assert not any(t.isActive() for t in win.findChildren(QTimer))


def test_defect_late_answer_warns(prompts):
    from PySide6.QtWidgets import QMessageBox
    win, manager, ask, visible, replies, checks = prompts
    future = ask("A")
    manager.cancel_job("A")
    visible()["A"].button(QMessageBox.StandardButton.Yes).click()
    until(lambda: "Pedido encerrado" in visible(), timeout=1)
    assert "já" in visible()["Pedido encerrado"].text()
    assert future.result(timeout=1).reason == "cancelled"
    assert len(replies) == 1 and replies[0][2] != threading.get_ident()
    visible()["Pedido encerrado"].accept()


def test_defect_cancel_one_of_two_prompts(prompts):
    from PySide6.QtWidgets import QMessageBox
    win, manager, ask, visible, replies, checks = prompts
    first, second = ask("A"), ask("B")
    manager.cancel_job("A")
    until(lambda: "A" not in visible(), timeout=1)
    assert first.result(timeout=1).reason == "cancelled"
    assert not second.done() and not replies
    visible()["B"].button(QMessageBox.StandardButton.Yes).click()
    until(second.done)
    assert second.result().option == "reprocess"
    assert len(replies) == 1 and replies[0][0] == second.result().request_id


def test_control_answer_only_selected_prompt(prompts):
    from PySide6.QtWidgets import QMessageBox
    win, manager, ask, visible, replies, checks = prompts
    first, second = ask("A"), ask("B")
    visible()["B"].button(QMessageBox.StandardButton.No).click()
    until(second.done)
    assert second.result().option == "skip" and not first.done()
    visible()["A"].button(QMessageBox.StandardButton.Yes).click()
    until(first.done)
    assert first.result().option == "reprocess"
    assert [r[0] for r in replies] == [second.result().request_id, first.result().request_id]
    assert all(r[2] != threading.get_ident() for r in replies)
