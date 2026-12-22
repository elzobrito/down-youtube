"""Janela opcional do YouTube Transcriber."""

import os
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMainWindow,
    QMessageBox, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from app import interactions, jobs, queue, settings
from gui.window_geometry import calculate_initial_geometry
from . import navigation, theme
from .bridge import Bridge
from .shortcuts import Shortcuts

APP_ID = "youtube-transcriber"
TITLE = "YouTube Transcriber"
ICON = Path(__file__).resolve().parents[1] / "assets" / "icon-512.png"


def configure_application(app):
    app.setApplicationName(APP_ID)
    app.setDesktopFileName(APP_ID)
    app.setApplicationDisplayName(TITLE)
    app.setWindowIcon(QIcon(str(ICON)))


def _button(label, tip):
    button = QPushButton(label)
    button.setAccessibleName(label)
    button.setToolTip(tip)
    button.setMinimumHeight(44)
    button.setIconSize(QSize(18, 18))
    button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    return button


def _startup(handler, validate):
    if validate is not None:
        validate()
    value = settings.get_setting_value("theme", theme.LIGHT)
    interactions.register_handler(handler)
    try:
        jobs.start_worker_loop()
    except Exception:
        interactions.unregister_handler(handler)
        raise
    return value


def _shutdown(job_id):
    if not jobs.shutdown_worker_for_exit(job_id):
        raise RuntimeError("O processamento ainda está encerrando. Tente fechar novamente.")
    interactions.unregister_handler()


def _cancel_running(job_id):
    if not job_id:
        running = jobs.list_jobs(status="running", limit=1)
        if not running or running[0].executor_pid != os.getpid():
            return False
        job_id = running[0].id
    return jobs.cancel_job(job_id)


class MainWindow(QMainWindow):
    interaction = Signal(object)
    ready = Signal()
    finished = Signal(int)

    def __init__(self, pages=None, *, validate=None, error_titles=None):
        super().__init__()
        self._error_titles = error_titles or {}
        self._exit_code = 0
        self.setWindowTitle(TITLE)
        self.setWindowIcon(QIcon(str(ICON)))
        self.setMinimumSize(1000, 650)
        area = self.screen().availableGeometry()
        size = calculate_initial_geometry(area.width(), area.height()).split("+")[0]
        self.resize(*map(int, size.split("x")))
        if QApplication.platformName() != "wayland":
            self.move(area.x() + max(0, (area.width() - self.width()) // 2),
                      area.y() + max(0, (area.height() - self.height()) // 2))

        self.bridge = Bridge(self)
        # Consultas em memória não esperam pelos serviços demorados das telas.
        self._interactions = Bridge(self, workers=1)
        self._prompts = {}
        self._prompt_timer = QTimer(self)
        self._prompt_timer.setInterval(250)
        self._prompt_timer.timeout.connect(self._check_prompts)
        self._polling_prompts = False
        # O início, as gravações de tema e a saída preservam a ordem dos pedidos.
        self._lifecycle = Bridge(self, workers=1)
        self._exiting = self._finished = self._checking = False
        self._theme_changed = False
        self.active_job_id = None
        self.pages = {p.name: p for p in (navigation.PAGES if pages is None else pages)}
        self.buttons = {}
        self.views = {}
        self._build()
        self.shortcuts = Shortcuts(self)
        self.apply_theme(theme.LIGHT)
        self.navigate("new_transcription")

        self.interaction.connect(self._prompt, Qt.ConnectionType.QueuedConnection)
        handler = self.interaction.emit
        request = self._lifecycle.submit(None, lambda *_: _startup(handler, validate))
        request.result.connect(self._started)
        request.error.connect(self._startup_failed)

    def _build(self):
        base = QWidget()
        base.setObjectName("background")
        self.setCentralWidget(base)
        row = QHBoxLayout(base)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(226)
        row.addWidget(sidebar)
        menu = QVBoxLayout(sidebar)
        menu.setContentsMargins(16, 24, 16, 18)
        menu.setSpacing(4)
        brand = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(QSize(32, 32), self.devicePixelRatioF()))
        brand.addWidget(logo)
        name = QLabel("Transcriber")
        name.setObjectName("brand")
        brand.addWidget(name, 1)
        menu.addLayout(brand)
        menu.addSpacing(20)
        for footer in (False, True):
            if footer:
                menu.addStretch()
            for page in self.pages.values():
                if page.footer != footer:
                    continue
                button = _button(page.title, f"Abrir {page.title}")
                button.setCheckable(True)
                button.clicked.connect(lambda checked, key=page.name: self.navigate(key))
                menu.addWidget(button)
                self.buttons[page.name] = button
        self.toggle = _button("Alternar tema", "Alternar entre tema claro e escuro")
        self.toggle.clicked.connect(self.toggle_theme)
        menu.addWidget(self.toggle)

        content = QVBoxLayout()
        content.setContentsMargins(34, 24, 34, 24)
        content.setSpacing(16)
        self.heading = QLabel()
        self.heading.setObjectName("heading")
        content.addWidget(self.heading)
        self.stack = QStackedWidget()
        content.addWidget(self.stack, 1)
        row.addLayout(content, 1)

    def _placeholder(self, name):
        view = QWidget()
        layout = QVBoxLayout(view)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        banner = theme.Banner()
        banner.setFixedHeight(136)
        bar = QHBoxLayout(banner)
        bar.setContentsMargins(26, 0, 26, 0)
        label = QLabel("Esta tela ainda não está disponível.")
        label.setObjectName("notice")
        bar.addWidget(label)
        layout.addWidget(banner)
        if name == "settings":
            about = _button("Sobre", f"Sobre o {TITLE}")
            about.setObjectName("about")
            about.clicked.connect(self.show_about)
            layout.addWidget(about, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()
        return view

    def navigate(self, name):
        page = self.pages[name]
        if name not in self.views:
            view = page.create(self) or self._placeholder(name)
            view.setAccessibleName(page.title)
            self.views[name] = view
            self.stack.addWidget(view)
        self.stack.setCurrentWidget(self.views[name])
        self.heading.setText(page.title)
        for key, button in self.buttons.items():
            button.setChecked(key == name)
        return self.views[name]

    def focus_link(self):
        view = self.navigate("new_transcription")
        if hasattr(view, "focus_link"):
            view.focus_link()
        else:
            self.buttons["new_transcription"].setFocus()

    def import_list(self):
        view = self.navigate("queue")
        if hasattr(view, "import_list"):
            view.import_list()

    def open_output_folder(self):
        view = self.stack.currentWidget()
        if hasattr(view, "open_output_folder"):
            view.open_output_folder()

    def enqueue(self, owner, value, **options):
        """Ponto comum às telas de entrada. A fila aceita outro item durante a execução."""
        request = self.bridge.submit(owner, lambda *_: queue.add_item(value, **options))
        request.error.connect(self._error)
        return request

    def _started(self, value):
        if not self._theme_changed:
            self.apply_theme(value)
        self.ready.emit()

    def _startup_failed(self, exc):
        self._exiting = True
        self.hide()
        title = next((text for kind, text in self._error_titles.items()
                      if isinstance(exc, kind)), None)
        self._exit_code = 2 if title else 1
        box = self._dialog(title or "Erro ao iniciar o aplicativo", str(exc))
        box.finished.connect(self._drain)
        box.open()

    def apply_theme(self, value):
        self.theme = theme.DARK if value == theme.DARK else theme.LIGHT
        theme.apply(self, self.theme)

    def toggle_theme(self):
        self._theme_changed = True
        value = theme.LIGHT if self.theme == theme.DARK else theme.DARK
        self.apply_theme(value)
        request = self._lifecycle.submit(None, lambda *_: settings.save_settings({"theme": value}))
        request.error.connect(self._error)

    def _dialog(self, title, text, question=False):
        box = QMessageBox(self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setWindowTitle(title)
        box.setAccessibleName(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        if question:
            box.setIcon(QMessageBox.Icon.Question)
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.setDefaultButton(QMessageBox.StandardButton.No)
            box.button(QMessageBox.StandardButton.Yes).setText("Sim")
            box.button(QMessageBox.StandardButton.No).setText("Não")
        else:
            box.setStandardButtons(QMessageBox.StandardButton.Ok)
        for button in box.buttons():
            button.setAccessibleName(button.text())
            button.setToolTip(button.text())
        return box

    def show_about(self):
        self._dialog("Sobre", f"{TITLE}\nTranscrição de áudio e vídeo com Whisper.").open()

    def _error(self, exc):
        self._dialog("Erro", str(exc)).open()

    @Slot(object)
    def _prompt(self, prompt):
        if self._exiting:
            return
        box = self._dialog(prompt.title, prompt.message, True)

        self._prompts[prompt.id] = box

        def answer(code):
            if not self._remove_prompt(prompt.id) or self._exiting:
                return
            choice = prompt.options[0] if code == QMessageBox.StandardButton.Yes else prompt.default_option
            request = self._interactions.submit(None, lambda *_: interactions.answer(prompt.id, choice))
            request.result.connect(self._answer_result)
            request.error.connect(self._error)

        box.finished.connect(answer)
        # Permite cancelar o trabalho ou sair enquanto o executor aguarda.
        box.show()
        if not self._prompt_timer.isActive():
            self._prompt_timer.start()

    def _remove_prompt(self, request_id):
        box = self._prompts.pop(request_id, None)
        if not self._prompts:
            self._prompt_timer.stop()
        return box

    def _answer_result(self, accepted):
        if not accepted and not self._exiting:
            self._dialog("Pedido encerrado", "Este pedido já tinha terminado.").show()

    def _check_prompts(self):
        if self._polling_prompts or not self._prompts:
            return
        self._polling_prompts = True
        # Uma resposta antiga não pode dispensar uma pergunta aberta depois da consulta.
        ids = set(self._prompts)

        def expired(stop, publish):
            return ids.difference(p.id for p in interactions.list_pending_interactions())

        def dismiss(expired_ids):
            self._polling_prompts = False
            for request_id in expired_ids:
                box = self._remove_prompt(request_id)
                if box is not None:
                    box.close()

        def failed(exc):
            self._polling_prompts = False
            self._error(exc)

        request = self._interactions.submit(None, expired)
        request.result.connect(dismiss)
        request.error.connect(failed)

    def cancel_active(self):
        if not self._exiting:
            job_id = self.active_job_id
            request = self.bridge.submit(None, lambda *_: _cancel_running(job_id), key="cancel")
            request.error.connect(self._error)

    def closeEvent(self, event):
        if self._finished:
            event.accept()
            return
        event.ignore()
        if self._checking or self._exiting:
            return
        self._checking = True
        request = self._lifecycle.submit(None, lambda *_: jobs.has_active_work())
        request.result.connect(self._confirm_exit)
        # Se o banco estiver ocupado, pedir confirmação por segurança.
        request.error.connect(lambda exc: self._confirm_exit(True))

    def _confirm_exit(self, busy):
        if busy:
            box = self._dialog("Confirmar saída", "Cancelar o processamento e sair?", True)
            box.finished.connect(self._decision)
            box.open()
        else:
            self._decision(QMessageBox.StandardButton.Yes)

    def _decision(self, code):
        self._checking = False
        if code != QMessageBox.StandardButton.Yes:
            return
        self._exiting = True
        self.centralWidget().setEnabled(False)
        self._prompt_timer.stop()
        self._prompts.clear()
        for box in self.findChildren(QMessageBox):
            box.hide()
        self.bridge.cancel_all()
        job_id = self.active_job_id
        request = self._lifecycle.submit(None, lambda *_: _shutdown(job_id))
        request.error.connect(self._shutdown_failed)
        request.result.connect(self._drain)

    def _shutdown_failed(self, exc):
        self._exiting = False
        self._error(exc)

    def _drain(self, _):
        self.bridge.drained.connect(self._interactions.shutdown)
        self._interactions.drained.connect(self._lifecycle.shutdown)
        self._lifecycle.drained.connect(self._finish)
        self.bridge.shutdown()

    def _finish(self):
        self._finished = True
        self.close()
        self.finished.emit(self._exit_code)


def create_application():
    # O portal precisa da identidade antes de o Qt abrir a conexão de sessão.
    QApplication.setDesktopFileName(APP_ID)
    QApplication.setApplicationName(APP_ID)
    app = QApplication([APP_ID])
    configure_application(app)
    return app


def run(validate, error_titles):
    app = create_application()
    app.setQuitOnLastWindowClosed(False)
    window = MainWindow(validate=validate, error_titles=error_titles)
    window.ready.connect(window.show)
    window.finished.connect(app.exit)
    return app.exec()
