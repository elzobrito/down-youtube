"""Nova transcrição. Consultas, arquivos e banco sempre pela ponte."""

import math
import os
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
from mimetypes import guess_type
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QImage
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
    QScrollArea, QVBoxLayout, QWidget,
)

from app import captions, devices, interactions, jobs, library, queue, settings
from app.cookie_source import available_browsers
from app.input_resolution import InputResolutionService, preview_image
from app.job_options import cookie_reference
from core.url_resolver import classify_youtube_url, is_http_url, is_youtube_url
from gui_qt import theme
from gui_qt.models import job_progress
from gui_qt.models.library import LibraryModel
from gui_qt.pages.library import Choice
from gui_qt.pages.playlist import PlaylistDialog
from gui_qt.widgets.hero import Check, Hero
from gui_qt.widgets.job_card import JobCard, action, plain
from gui_qt.widgets.library_view import LibraryView
from gui_qt.widgets.link_field import LinkField, from_mime
from gui_qt.widgets.preview_card import PreviewCard, clock, total_time
from utils.runtime_stats import CpuMonitor

FINAL = ("done", "failed", "cancelled")
ACTIVE_MS, IDLE_MS = 400, 1500
RECENT = 6
TITLE_MARK = "✅ Download: "  # o log informa o título do link antes do fim do trabalho
PARALLEL_LOOKUPS = 4
PREVIEW_MS = 600  # espera depois de mudar o campo
MEDIA = {
    "mp4", "mkv", "mov", "webm", "avi", "m4v", "mpg", "mpeg", "ts", "mts", "m2ts", "wmv", "flv", "3gp", "ogv",
    "wav", "mp3", "m4a", "aac", "flac", "ogg", "oga", "opus", "wma", "aiff", "aif", "amr", "mka",
}
LANGUAGES = (
    ("pt", "Português", "portuguese"), ("en", "Inglês", "english"), ("es", "Espanhol", "spanish"),
    ("fr", "Francês", "french"), ("de", "Alemão", "german"), ("it", "Italiano", "italian"),
    ("ja", "Japonês", "japanese"), ("zh", "Chinês", "chinese"), ("ru", "Russo", "russian"),
    ("ko", "Coreano", "korean"), ("auto", "Detectar", "auto"),
)
CLEANING = (("off", "Desligada"), ("light", "Leve"), ("speech", "Reforçada para voz"))
QUALITIES = ((None, "Máxima"), (2160, "Até 2160p (4K)"), (1080, "Até 1080p"), (720, "Até 720p"), (480, "Até 480p"))


@dataclass
class Entry:
    raw: str
    kind: str  # local | video | video_in_list | list | external | invalid
    value: str = ""
    reason: str = ""


def classify(raw):
    """Consulta o disco: chamar fora da thread da janela."""
    if is_http_url(raw):
        if not is_youtube_url(raw):
            return Entry(raw, "external", raw)
        kind = {"playlist": "list", "video_with_playlist_context": "video_in_list"}.get(
            classify_youtube_url(raw), "video")
        return Entry(raw, kind, raw)
    url = QUrl(raw)
    path = Path(url.toLocalFile() if url.isLocalFile() else raw).expanduser()
    try:
        if path.is_dir():
            return Entry(raw, "invalid", reason="é uma pasta")
        if not path.is_file():
            reason = "arquivo não encontrado" if os.sep in raw or path.suffix else "não é um link nem um arquivo"
            return Entry(raw, "invalid", reason=reason)
    except (OSError, ValueError):
        return Entry(raw, "invalid", reason="não é um link nem um arquivo")
    kind = guess_type(path.name)[0] or ""
    if path.suffix[1:].lower() in MEDIA or kind.startswith(("audio/", "video/")):
        return Entry(raw, "local", str(path.absolute()))
    return Entry(raw, "invalid", reason="não é áudio nem vídeo")


def read_lines(lines):
    entries = []
    for line in lines:
        parts = line.split()
        # Links separados por espaço. Um caminho de arquivo pode conter espaços.
        entries += [classify(part) for part in (parts if all(map(is_http_url, parts)) else [line])]
    return entries


@dataclass
class Item:
    """O que vai para a fila, com o que se sabe para mostrar antes."""

    value: str
    kind: str  # url | local
    title: str
    channel: str = ""
    duration: float | None = None
    blocked: str = ""  # por que não pode ser escolhido
    playlist: str = ""  # nome da lista de onde veio


def listed_items(result, seen):
    """Itens de uma consulta. `seen` guarda os endereços anteriores, para apontar repetidos."""
    items, many = [], len(result.items) > 1
    for found in result.items:
        reason = getattr(found, "unavailable", None) or ""
        if many and not reason and (found.url in seen or getattr(found, "duplicate", False)):
            reason = "repetido"
        seen.add(found.url)
        items.append(Item(found.url, "url", found.title or found.url, getattr(found, "channel", None) or "",
                          getattr(found, "duration", None), reason, getattr(found, "playlist_title", None) or ""))
    return items


def wait_for(stop, handle):
    while not stop.is_set() and handle.snapshot().status in ("pending", "running"):
        stop.wait(.05)
    return handle.snapshot()


def look_ahead(stop, resolver, line, options):
    """Prévia de uma única entrada: (entrada, sessão, resultado), ou None se não há o que mostrar."""
    entries = read_lines([line])
    if len(entries) != 1 or entries[0].kind == "invalid":
        return None
    cookies = cookie_reference(options)
    handle = resolver.submit([entries[0].value], expand_watch_list=False, cookies_path=cookies, details=True)
    result = wait_for(stop, handle)
    if stop.is_set():
        handle.cancel()
        return None
    return entries[0], cookies, result


def resolve(stop, resolver, entries, whole_lists, cookies):
    """Como `look_up`, só com (valor, tipo, título) de cada item."""
    found = look_up(stop, resolver, entries, whole_lists, cookies)
    if found is None:
        return None
    items, problems, listed = found
    return [(item.value, item.kind, item.title) for item in items], problems, listed


def look_up(stop, resolver, entries, whole_lists, cookies, known=None, details=False):
    """Devolve (itens, problemas, quantidade vinda de listas), na ordem digitada.

    `details`: aponta os vídeos repetidos e indisponíveis das listas.
    `known`: resultado da prévia por (entrada, lista inteira, sessão), para não consultar de novo.
    """
    def lookup(entry):
        return entry.kind in ("list", "external") or entry.kind == "video_in_list" and whole_lists

    found, seen = {}, set()
    for i, entry in enumerate(entries):
        result = (known or {}).get((entry.value, entry.kind == "video_in_list" and whole_lists, cookies))
        if result is not None:
            found[i] = result
    waiting = [i for i, entry in enumerate(entries) if entry.kind not in ("local", "invalid") and i not in found]
    for start in range(0, len(waiting), PARALLEL_LOOKUPS):
        handles = {
            i: resolver.submit([entries[i].value], expand_watch_list=whole_lists, cookies_path=cookies,
                               **({"details": True} if details and lookup(entries[i]) else {}))
            for i in waiting[start:start + PARALLEL_LOOKUPS]
        }
        for i, handle in handles.items():
            found[i] = wait_for(stop, handle)
        if stop.is_set():
            for handle in handles.values():
                handle.cancel()
            return None
    items, problems, listed = [], [], 0
    for i, entry in enumerate(entries):
        if entry.kind == "invalid":
            problems.append(entry)
        elif entry.kind == "local":
            items.append(Item(entry.value, "local", Path(entry.value).name))
        else:
            result = found[i]
            if result.status != "done" or not result.items:
                entry.reason = ("a consulta demorou demais" if result.status == "expired" else
                                "lista vazia ou sem acesso" if entry.kind != "external" else "não foi possível consultar")
                problems.append(entry)
                continue
            items += listed_items(result, seen if details else set())
            if lookup(entry) and len(result.items) > 1:
                listed += len(result.items)
    return items, problems, listed


@dataclass
class Snapshot:
    job: object = None  # o trabalho acompanhado
    ended: tuple = ()  # outros desta tela, encerrados entre duas consultas
    next: object = None
    waiting: int = 0
    asking: bool = False
    pausable: bool = False
    held: bool = False  # o próximo desta tela está pausado na Fila
    stalled: str = ""


def observe(current, mine):
    """Acompanha a vez em todo o sistema: pode ser outro trabalho, até de outro processo."""
    snap = Snapshot(job=jobs.get_job(current) if current else None)
    active = snap.job if snap.job and (snap.job.status == "running" or snap.job.log_pending) else None
    if active is None:
        ended = []
        for jid in mine:
            if jid == current:
                continue
            job = jobs.get_job(jid)
            if job is not None and job.status not in FINAL:
                batch = queue.get_batch(job.batch_id) if job.batch_id else None
                snap.held = job.status == "draft" or job.paused_at is not None or bool(batch) and batch.state == "paused"
                break
            ended.append(job or jid)
        snap.ended = tuple(ended)
        running = jobs.list_jobs(status="running", limit=1)
        snap.next = active = running[0] if running else None
    snap.waiting = sum(job.paused_at is None for job in jobs.list_jobs(status="queued", limit=1000))
    if active is not None:
        if active.executor_pid == os.getpid():
            snap.pausable = jobs.can_pause_download(active)
            snap.asking = bool(interactions.list_pending_interactions(active.id))
        else:
            snap.stalled = next((s["message"] for s in jobs.list_stalled_jobs() if s["id"] == active.id), "")
    return snap


def cancel_plan(job_id):
    job = jobs.get_job(job_id)
    if job is None or job.status in FINAL:
        return None
    batch = queue.list_batch_items(job.batch_id) if job.batch_id else []
    return job, sum(item.status not in FINAL and item.id != job.id for item in batch)


def existing_folder(path):
    folder = Path(path or "").expanduser()
    return folder.absolute() if path and folder.is_dir() else None


def show_folder(folder, say):
    """Abre a pasta de saída no gerenciador de arquivos do sistema."""
    if folder is None:
        say("A pasta de saída ainda não existe. Ela é criada na primeira transcrição.", "error")
    elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
        say("Nenhum aplicativo abriu a pasta de saída.", "error")


class RecentView(LibraryView):
    """Altura do conteúdo: quem rola é a página."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setAccessibleName("Transcrições recentes. Pressione Enter para abrir na Biblioteca.")

    def reflow(self):
        super().reflow()
        grid = self.gridSize()
        columns = max(1, (self.viewport().width() - 5) // grid.width())
        count = self.model().rowCount() if self.model() else 0
        self.setFixedHeight(math.ceil(count / columns) * grid.height() + 6)


class NewTranscriptionPage(QWidget):
    def __init__(self, window, *, resolver=None):
        super().__init__(window)
        self.window_ = window
        self.bridge = window.bridge
        self.resolver = resolver or InputResolutionService()
        self.setAcceptDrops(True)
        self._touched = set()
        self._cli = None  # whisper-cli cujas placas já foram listadas
        self._resolving = self._observing = self._previewing = None
        self._known = {}  # a prévia pronta, para não consultar de novo ao enviar
        self._clip = ""  # último link oferecido: não volta ao campo depois de usado
        self.current = None  # trabalho na tela
        self._reported = True  # o fim do trabalho atual já foi mostrado
        self.mine = deque()
        self.titles = {}
        self.counts = Counter()
        self._cancelling = False
        self._started = self._changed_at = self._seen = None
        self._reader = jobs.JobLogReader()
        self._cpu = None
        self._theme = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.poll)
        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.setInterval(PREVIEW_MS)
        self._typing.timeout.connect(self.preview)
        self._build()
        self._style(window.theme)
        window.installEventFilter(self)
        window.finished.connect(self._stop_cpu)

    # Montagem

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("page")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Sempre presente para a largura não oscilar; some quando não há o que rolar.
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        bar = self.scroll.verticalScrollBar()
        bar.rangeChanged.connect(lambda low, high: bar.setEnabled(high > low))
        outer.addWidget(self.scroll)
        body = QWidget()
        body.setObjectName("pageBody")
        self.scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(14)

        banner = Hero()
        inner = QVBoxLayout(banner)
        inner.setContentsMargins(24, 22, 24, 22)
        inner.setSpacing(12)
        question = QLabel("O que você quer transcrever?")
        question.setObjectName("notice")
        inner.addWidget(question)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.field = LinkField()
        self.field.submitted.connect(lambda: self.submit(True))
        self.field.textChanged.connect(self._edited)
        self.start = action("Transcrever", lambda: self.submit(True), "Transcrever agora (Enter)")
        self.start.setObjectName("start")
        self.later = action("Pôr na fila", lambda: self.submit(False), "Guardar na fila sem iniciar")
        self.open = action("Abrir arquivo", self.choose_files, "Escolher arquivos de áudio ou vídeo")
        row.addWidget(self.field, 1, Qt.AlignmentFlag.AlignTop)
        for button in (self.start, self.later, self.open):
            button.setMinimumHeight(44)
            row.addWidget(button, 0, Qt.AlignmentFlag.AlignTop)
        self.later.setObjectName("ghost")
        self.open.setObjectName("ghost")
        inner.addLayout(row)
        layout.addWidget(banner)

        self.notice = plain("pageNotice", wrap=True)
        self.abort = action("Cancelar consulta", self.cancel_lookup)
        notes = QHBoxLayout()
        notes.addWidget(self.notice, 1)
        notes.addWidget(self.abort)
        layout.addLayout(notes)
        self.notice.hide()
        self.abort.hide()
        self.ahead = PreviewCard()
        self.ahead.asked.connect(self.preview)
        self.ahead.stopped.connect(self.cancel_preview)
        self.ahead.choose.connect(lambda: self.submit(True, choose=True))
        layout.addWidget(self.ahead)

        options = QFrame()
        options.setObjectName("card")
        grid = QGridLayout(options)
        grid.setContentsMargins(18, 12, 18, 12)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(5)
        self.language = self._choice("Idioma", "Idioma falado", [(c, n) for c, n, _ in LANGUAGES])
        self.cleaning = self._choice("Limpeza de áudio", "Reduz ruído antes de transcrever", CLEANING)
        self.session = self._choice("Login do site", "Usa o login de um navegador deste computador em sites que exigem conta",
                                    ((None, "Das configurações"), ("none", "Sem login")))
        self.session.currentIndexChanged.connect(lambda *_: self._session_changed())
        self.device = self._choice(
            "Dispositivo", "Automático usa a placa de vídeo e passa ao processador se ela falhar.\n"
            "Com uma placa escolhida, o aplicativo pergunta antes de trocar",
            ((None, "Das configurações"), ("auto", "Automático"), ("cpu", "Processador")))
        self.text_source = self._choice(
            "Origem do texto",
            "Define se o texto vem do Whisper ou aproveita legendas do vídeo",
            [(code, label) for code, label, _ in captions.TEXT_SOURCE_OPTIONS],
        )
        self.text_source.currentIndexChanged.connect(lambda *_: self._text_source_options())
        self.caption_language = self._choice(
            "Idioma da legenda",
            "Idioma exigido para aceitar uma legenda",
            [(None, "Mesmo da transcrição"), *((c, n) for c, n, _ in LANGUAGES if c != "auto"), ("auto", "Qualquer disponível")],
        )
        for choice in (self.language, self.cleaning, self.session, self.device, self.text_source, self.caption_language):
            # Quatro colunas cabem na janela mínima; a lista aberta mostra o nome inteiro.
            choice.setSizeAdjustPolicy(choice.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            choice.setMinimumContentsLength(8)
            choice.view().setMinimumWidth(choice.view().sizeHintForColumn(0) + 24)
        self.quality = self._choice("Qualidade do vídeo", "Vale quando o vídeo é guardado", QUALITIES)
        self.keep_video = Check("Guardar vídeo")
        self.keep_audio = Check("Guardar áudio")
        for box in (self.keep_video, self.keep_audio):
            box.setAccessibleName(box.text())
            box.setToolTip("Manter o arquivo na pasta de saída depois de transcrever")
            box.setMinimumHeight(36)
            box.clicked.connect(lambda *_, box=box: self._touched.add(box))
        self.keep_video.toggled.connect(self._video_options)
        for column, (text, choice) in enumerate((
            ("Idioma", self.language), ("Limpeza de áudio", self.cleaning), ("Login do site", self.session),
            ("Dispositivo", self.device),
        )):
            grid.addWidget(self._caption(text, choice), 0, column)
            grid.addWidget(choice, 1, column)
            grid.setColumnStretch(column, 1)
        caption_row = QHBoxLayout()
        caption_row.setSpacing(8)
        caption_row.addWidget(self._caption("Origem do texto", self.text_source))
        caption_row.addWidget(self.text_source, 11)
        self.caption_language_label = self._caption("Idioma da legenda", self.caption_language)
        caption_row.addWidget(self.caption_language_label)
        caption_row.addWidget(self.caption_language, 10)
        grid.addLayout(caption_row, 2, 0, 1, 4)
        second = QHBoxLayout()
        second.setSpacing(18)
        second.addWidget(self.keep_audio)
        second.addWidget(self.keep_video)
        self.quality_label = self._caption("Qualidade do vídeo", self.quality)
        second.addWidget(self.quality_label)
        second.addWidget(self.quality)
        second.addStretch()
        grid.addLayout(second, 3, 0, 1, 4)
        layout.addWidget(options)
        self._video_options(False)
        self._text_source_options()

        self.card = JobCard()
        self.card.hide()
        self.card.cancel.connect(self.ask_cancel)
        self.card.pause.connect(self.pause)
        self.card.terminate.connect(self.ask_terminate)
        self.card.save.connect(self.save_log)
        self.card.erase.connect(self.ask_erase)
        layout.addWidget(self.card)

        head = QHBoxLayout()
        caption = QLabel("Transcrições recentes")
        caption.setObjectName("section")
        self.more = action("Ver biblioteca", lambda: self.window_.navigate("library"))
        self.more.setObjectName("plainButton")
        self.folder = action("Abrir pasta", self.open_output_folder, "Abrir a pasta de saída")
        self.folder.setObjectName("plainButton")
        head.addWidget(caption, 1)
        head.addWidget(self.folder)
        head.addWidget(self.more)
        self.recent_head = QWidget()
        self.recent_head.setLayout(head)
        head.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.recent_head)
        self.recent = RecentView(self)
        self.model = LibraryModel(self)
        self.recent.setModel(self.model)
        self.recent.clicked.connect(self.open_recent)
        self.recent.activated.connect(self.open_recent)
        layout.addWidget(self.recent)
        self.recent_head.hide()
        self.recent.hide()
        layout.addStretch()

    def _choice(self, name, tip, items):
        choice = Choice()
        choice.setAccessibleName(name)
        choice.setToolTip(tip)
        choice.setMinimumHeight(36)
        # Sem isto, a roda do mouse sobre a lista muda a opção em vez de rolar a página.
        choice.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        choice.wheelEvent = lambda event: event.ignore()
        for code, text in items:
            choice.addItem(text, code)
        choice.activated.connect(lambda *_: self._touched.add(choice))
        return choice

    @staticmethod
    def _caption(text, buddy):
        label = QLabel(text)
        label.setObjectName("muted")
        label.setBuddy(buddy)
        return label

    def _video_options(self, keep):
        self.quality.setVisible(keep)
        self.quality_label.setVisible(keep)

    def _text_source_options(self):
        mode = self.text_source.currentData() or captions.TEXT_SOURCE_WHISPER
        use_captions = mode != captions.TEXT_SOURCE_WHISPER
        self.caption_language_label.setVisible(use_captions)
        self.caption_language.setVisible(use_captions)
        tip = next((desc for code, _, desc in captions.TEXT_SOURCE_OPTIONS if code == mode), "")
        if tip:
            self.text_source.setToolTip(tip)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange):
            if self._theme != watched.theme:
                self._style(watched.theme)
        return False

    def _style(self, value):
        self._theme = value
        dark = value == theme.DARK
        bg, panel, line, text, muted, danger = (
            ("#101c1e", "#16272b", "#40585b", "#f4fbfc", "#b5cbcf", "#ffacaa") if dark else
            ("#f4f7f6", "#ffffff", "#cfdfdc", "#142931", "#465e64", "#a32729"))
        accent, tint = ("#64e7c5", "#1b413e") if dark else ("#006a55", "#dcf4eb")
        self.card.set_colors(accent, muted, danger, dark)
        self.recent.delegate.dark = dark
        self.keep_video.mark = self.keep_audio.mark = panel
        self.setStyleSheet(f"""
            QScrollArea, #pageBody {{ background: transparent; border: none; }}
            #card {{ background: {panel}; border: 1px solid {line}; border-radius: 14px; }}
            #card QLabel, QCheckBox {{ background: transparent; }}
            #section {{ font-size: 17px; font-weight: 700; }}
            #jobTitle {{ font-size: 17px; font-weight: 700; }}
            #muted {{ color: {muted}; font-size: 13px; }}
            #jobStatus, #pageNotice {{ font-size: 14px; font-weight: 600; color: {text}; }}
            #jobStatus[level="success"], #pageNotice[level="success"] {{ color: {accent}; }}
            #jobStatus[level="error"], #pageNotice[level="error"] {{ color: {danger}; }}
            QPushButton, QComboBox {{ border: 1px solid {line}; border-radius: 8px; background: {panel};
                color: {text}; padding: 4px 12px; font-size: 14px; text-align: center; }}
            QPushButton:hover {{ background: {tint}; color: {accent}; }}
            QPushButton:disabled {{ color: {muted}; }}
            QPushButton#plainButton {{ border: 2px solid transparent; background: transparent; color: {accent};
                font-weight: 600; padding: 2px 6px; }}
            #links {{ background: {panel}; color: {text}; border: 2px solid {line}; border-radius: 10px;
                padding: 6px 10px; font-size: 15px; }}
            QPushButton#start {{ background: #64e7c5; color: #0c2722; border: 2px solid transparent;
                border-radius: 10px; font-weight: 700; padding: 4px 22px; }}
            QPushButton#start:hover {{ background: #8af0d6; }}
            QPushButton#start:disabled {{ background: #3f7a6d; color: #c5ddd7; }}
            QPushButton#ghost {{ background: rgba(255,255,255,30); color: white; border: 1px solid rgba(255,255,255,70);
                border-radius: 10px; padding: 4px 16px; }}
            QPushButton#ghost:hover {{ background: rgba(255,255,255,60); }}
            QPushButton#ghost:disabled {{ color: #9fbab4; }}
            QPushButton#start:focus, QPushButton#ghost:focus {{ border: 2px solid white; }}
            QPushButton:focus, QPushButton#plainButton:focus, QComboBox:focus, #links:focus,
            JobLog:focus {{ border: 2px solid {accent}; }}
            QCheckBox {{ spacing: 8px; }}
            QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid {muted}; border-radius: 4px;
                background: {panel}; }}
            QCheckBox::indicator:checked {{ background: {accent}; border-color: {accent}; }}
            QCheckBox:focus {{ color: {accent}; text-decoration: underline; }}
            QComboBox::drop-down {{ border: none; width: 24px; }}
            QComboBox QAbstractItemView {{ background: {panel}; color: {text}; padding: 5px;
                selection-background-color: {tint}; selection-color: {accent}; }}
            QProgressBar {{ background: {line}; border: none; border-radius: 4px; }}
            QProgressBar::chunk {{ background: {accent}; border-radius: 4px; }}
            JobLog, QScrollArea#technical {{ background: {bg}; border: 1px solid {line}; border-radius: 8px;
                padding: 6px; font-size: 13px; }}
            QScrollArea#technical QLabel {{ font-size: 13px; padding: 4px; }}
            LibraryView {{ background: transparent; border: 2px solid transparent; }}
            QScrollBar:vertical {{ border: none; background: transparent; width: 10px; }}
            QScrollBar::handle:vertical {{ background: {line}; border-radius: 5px; min-height: 30px; }}
            QScrollBar::handle:vertical:hover {{ background: {muted}; }}
            QScrollBar::handle:vertical:disabled {{ background: transparent; }}
            QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
        """)
        self.recent.viewport().update()

    # Abertura e opções

    def showEvent(self, event):
        super().showEvent(event)
        if event.spontaneous():
            return
        self._load()
        self.offer_clipboard()
        self.poll()

    def _submit(self, service, done=None, failed=None, key=None):
        """Pedido à ponte. Sem efeito com a janela fechando."""
        if self.window_._exiting:
            return None
        try:
            request = self.bridge.submit(self, service, key=key)
        except RuntimeError:
            return None
        if done:
            request.result.connect(done)
        request.error.connect(failed or self._failed)
        return request

    def _failed(self, exc):
        self.say(f"Não foi possível concluir. {exc}", "error")

    def _load(self):
        self._submit(lambda *_: (settings.get_all_settings(), available_browsers()), self._defaults, key="settings")
        self._load_recent()

    def _defaults(self, result):
        values, browsers = result
        for code, name in browsers.items():
            if self.session.findData(code) < 0:
                self.session.addItem(name, code)
        spoken = (values.get("whisper_language") or "pt").strip() or "pt"
        if self.language not in self._touched:
            row = next((i for i, names in enumerate(LANGUAGES) if spoken.lower() in (names[0], names[2])), None)
            if row is None:
                row = self.language.findData(spoken)
            if row < 0:
                self.language.addItem(spoken, spoken)
                row = self.language.count() - 1
            self.language.setCurrentIndex(row)
        if self.cleaning not in self._touched:
            self.cleaning.setCurrentIndex(max(0, self.cleaning.findData(values.get("asr_audio_preprocess") or "off")))
        for box, key in ((self.keep_video, "keep_video"), (self.keep_audio, "keep_audio")):
            if box not in self._touched:
                box.setChecked(values.get(key) == "1")
        path = values.get("whisper_cli")
        if path != self._cli:
            self._cli = path
            self._submit(lambda stop, _: devices.list_gpus(path, stop), self._list_gpus, lambda _: None, key="devices")

    def _list_gpus(self, gpus):
        for gpu in gpus:
            if self.device.findData(gpu["device"]) < 0:
                self.device.addItem(gpu["name"].removeprefix("NVIDIA ").removeprefix("GeForce "), gpu["device"])
        self.device.view().setMinimumWidth(self.device.view().sizeHintForColumn(0) + 24)

    def options(self):
        """O que está na tela vale para os itens enviados agora, e só para eles."""
        text_src = self.text_source.currentData() or captions.TEXT_SOURCE_WHISPER
        chosen = {
            "language": self.language.currentData(),
            "text_source": text_src,
            "caption_language": self.caption_language.currentData() if text_src != captions.TEXT_SOURCE_WHISPER else None,
            "asr_audio_preprocess": self.cleaning.currentData(),
            "keep_video": self.keep_video.isChecked(),
            "keep_audio": self.keep_audio.isChecked(),
            "video_max_height": self.quality.currentData() if self.keep_video.isChecked() else None,
        }
        device = self.device.currentData()
        if device:
            chosen.update(device=device, device_required=device.startswith("gpu:"))
        session = self.session.currentData()
        if session == "none":
            chosen["cookie_source"] = "none"
        elif session:
            chosen.update(cookie_source="browser", browser_name=session)
        return chosen

    def _load_recent(self):
        self._submit(lambda *_: library.query_transcriptions(query="", language="", limit=RECENT, offset=0),
                     self._recent_loaded, key="recent")

    def _recent_loaded(self, page):
        self.model.replace(page["items"], page["total"])
        self.recent_head.setVisible(bool(page["items"]))
        self.recent.setVisible(bool(page["items"]))
        self.recent.reflow()

    def open_recent(self, index):
        if not index.isValid():
            return
        tid = index.data(Qt.ItemDataRole.UserRole)["id"]
        page = self.window_.navigate("library")
        model = getattr(page, "model", None)
        if not isinstance(model, LibraryModel):
            return

        def show():
            row = model.row(tid)
            if row is not None:
                page.open_index(model.index(row))
            return row is not None

        if not show():
            def loaded():
                # A lista é esvaziada antes de receber os itens.
                if model.items:
                    model.modelReset.disconnect(loaded)
                    QTimer.singleShot(0, page, show)
            model.modelReset.connect(loaded)

    # Entrada

    def focus_link(self):
        self.field.setFocus()
        self.field.selectAll()

    def _clipboard_link(self):
        text = QApplication.clipboard().text().strip()
        return text if is_http_url(text) and len(text.split()) == 1 else ""

    def offer_clipboard(self):
        link = self._clipboard_link()
        if link and link != self._clip and not self.field.lines() and not self._resolving:
            self._clip = link
            self._fill([link])
            self.field.selectAll()
            self.ahead.offer()  # sem consultar o site antes de um pedido

    # Prévia

    def _fill(self, lines):
        """Muda o campo sem buscar a prévia."""
        self.field.set_lines(lines)
        self._typing.stop()

    def _edited(self):
        self._drop_preview()
        if len(self.field.lines()) == 1:
            self._typing.start()

    def _drop_preview(self):
        self._typing.stop()
        if self._previewing:
            self._previewing.cancel()
            self._previewing = None
        self._known = {}
        self.ahead.clear()

    def _session_changed(self):
        """Uma lista particular só aparece com o login certo."""
        if self.ahead.state in ("loading", "ready", "failed") and not self._resolving:
            self._edited()

    def cancel_preview(self):
        self._drop_preview()
        self.ahead.offer()

    def preview(self):
        lines = self.field.lines()
        if len(lines) != 1 or self._resolving:
            return
        self._drop_preview()
        options = self.options()
        self.ahead.loading()
        self._previewing = self._submit(lambda stop, _: look_ahead(stop, self.resolver, lines[0], options),
                                        self._previewed, lambda exc: self._no_preview("a consulta falhou"),
                                        key="preview")

    def _no_preview(self, reason):
        self._previewing = None
        self.ahead.failed(reason)

    def _previewed(self, found):
        self._previewing = None
        if found is None:
            self.ahead.clear()
            return
        entry, cookies, result = found
        first = result.items[0] if result.items else None
        if result.status != "done" or first is None or not first.title:
            self._no_preview("a consulta demorou demais" if result.status == "expired" else
                             "lista vazia ou sem acesso" if entry.kind == "list" else
                             "não foi possível ler o arquivo" if entry.kind == "local" else
                             "o site não informou este vídeo")
            return
        if entry.kind != "local":
            self._known = {(entry.value, False, cookies): result}
        items = listed_items(result, set())
        many = len(items) > 1
        if many:
            free = [item for item in items if not item.blocked]
            title = items[0].playlist or "Lista de vídeos"
            detail = [f"Lista com {len(items)} vídeos", total_time(free)]
            if len(free) < len(items):
                away = len(items) - len(free)
                detail.append(f"{away} {'repetido ou indisponível' if away == 1 else 'repetidos ou indisponíveis'}")
        else:
            title = first.title
            detail = [items[0].channel, clock(items[0].duration) or "duração não informada"]
            if entry.kind == "video_in_list":
                detail.append("faz parte de uma lista")
        self.ahead.ready(title, " · ".join(filter(None, detail)), many)
        picture = next((item for item in result.items if not getattr(item, "unavailable", None)), first)

        def image(stop, _):
            data = preview_image(picture, stop.is_set)
            loaded = QImage.fromData(data) if data else QImage()
            return None if loaded.isNull() else loaded

        self._previewing = self._submit(image, self._pictured, lambda _: self._pictured(None), key="preview")

    def _pictured(self, image):
        self._previewing = None
        self.ahead.picture.show_image(image)

    def choose_files(self):
        dialog = QFileDialog(self, "Escolher áudio ou vídeo")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        patterns = " ".join(f"*.{ext} *.{ext.upper()}" for ext in sorted(MEDIA))
        dialog.setNameFilters([f"Áudio e vídeo ({patterns})", "Todos (*)"])
        dialog.filesSelected.connect(self.add_files)
        dialog.open()

    def add_files(self, paths):
        self.field.add_lines(paths)
        self.start.setFocus()

    def dragEnterEvent(self, event):
        if not self._resolving and (event.mimeData().hasUrls() or event.mimeData().hasText()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.field.add_lines(from_mime(event.mimeData()))
        event.acceptProposedAction()
        self.start.setFocus()

    def say(self, text, level="info"):
        self.notice.setText(text)
        self.notice.setVisible(bool(text))
        self.notice.setProperty("level", level)
        self.notice.style().polish(self.notice)

    def _ask(self, title, text, choices, reject="Cancelar"):
        """choices: [(rótulo, ação)]. Fechar a caixa não faz nada."""
        box = QMessageBox(self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle(title)
        box.setAccessibleName(title)
        box.setText(text)
        actions = {box.addButton(name, QMessageBox.ButtonRole.ActionRole): run for name, run in choices}
        cancel = box.addButton(reject, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        for button in box.buttons():
            button.setAccessibleName(button.text())

        def decide():
            run = actions.get(box.clickedButton())
            if run and not self.window_._exiting:
                run()

        box.finished.connect(decide)
        box.open()

    def submit(self, start, choose=False):
        if self._resolving:
            return
        self._typing.stop()
        if self.ahead.state == "loading":
            self._drop_preview()  # o envio não espera a prévia
        lines = self.field.lines()
        if not lines:
            link = self._clipboard_link()
            if link:
                def use():
                    self.field.set_lines([link])
                    self.submit(start)
                self._ask("Link copiado", f"Usar o link que está copiado?\n\n{link}", [("Usar link", use)])
            else:
                self.say("Cole um link ou escolha um arquivo.", "error")
                self.field.setFocus()
            return
        options = self.options()
        self._look(True, "Conferindo…")
        self._resolving = self._submit(
            lambda *_: read_lines(lines), lambda entries: self._classified(entries, options, start, choose),
            self._look_failed)

    def _look(self, busy, text=""):
        for widget in (self.field, self.start, self.later, self.open):
            widget.setEnabled(not busy)
        self.abort.setVisible(busy)
        self.say(text)
        if not busy:
            self._resolving = None

    def _look_failed(self, exc):
        self._look(False)
        self._failed(exc)

    def cancel_lookup(self):
        if self._resolving:
            self._resolving.cancel()
        self._look(False, "Consulta cancelada. Nada foi adicionado.")
        self.field.setFocus()

    def _classified(self, entries, options, start, choose=False):
        linked = sum(entry.kind == "video_in_list" for entry in entries)
        if not linked:
            self._resolve(entries, options, start, False, choose)
            return
        self._look(False)
        one = linked == 1
        self._ask(
            "Vídeo dentro de uma lista",
            ("Este link é de um vídeo que está em uma lista." if one
             else f"{linked} links são de vídeos que estão em listas.") + "\n\nO que transcrever?",
            [("Só o vídeo" if one else "Só os vídeos", lambda: self._resolve(entries, options, start, False)),
             ("A lista inteira" if one else "As listas inteiras", lambda: self._resolve(entries, options, start, True))])

    def _resolve(self, entries, options, start, whole_lists, choose=False):
        self._look(True, "Consultando os links…" if any(e.kind != "local" for e in entries) else "Conferindo…")

        known = self._known

        def work(stop, _):
            cookies = cookie_reference(options)
            return look_up(stop, self.resolver, entries, whole_lists, cookies, known, details=True)

        self._resolving = self._submit(
            work,
            lambda result: self._resolved(*result, options, start, choose), self._look_failed)

    def _resolved(self, items, problems, listed, options, start, choose=False):
        self._look(False)
        free = [item for item in items if not item.blocked]
        if not items:
            self._finish_entry(0, problems, start)
        elif not free:
            self.say("Nenhum vídeo está disponível: " + ", ".join(sorted({item.blocked for item in items})) + ".", "error")
        elif listed and choose:
            self._choose(items, problems, options)
        elif listed:
            away = len(items) - len(free)
            left = (f"\n{away} {'repetido ou indisponível fica' if away == 1 else 'repetidos ou indisponíveis ficam'} "
                    "de fora." if away else "")
            self._ask(
                "Lista encontrada",
                f"São {len(items)} itens no total, {listed} deles vindos de listas.{left}\n\nAdicionar todos?",
                [(f"Adicionar os {len(free)}", lambda: self._enqueue(free, problems, options, start)),
                 ("Escolher vídeos", lambda: self._choose(items, problems, options))])
        else:
            self._enqueue(free, problems, options, start)

    def _choose(self, items, problems, options):
        lists = {item.playlist for item in items}
        dialog = PlaylistDialog(self, items, (len(lists) == 1 and lists.pop()) or "Vídeos encontrados",
                                self._theme == theme.DARK)
        dialog.chosen.connect(lambda chosen, start: self._enqueue(chosen, problems, options, start))
        dialog.open()

    def _enqueue(self, items, problems, options, start):
        batch = {}
        if start:
            # Com lote, mesmo de um item, o envio aparece na Fila e pode ser pausado lá.
            batch = dict(batch_id=str(uuid.uuid4()),
                         batch_title=f"Nova transcrição ({len(items)} {'item' if len(items) == 1 else 'itens'})")
        values = [(item.value, item.kind) for item in items]
        self._look(True, "Adicionando…")
        self.abort.hide()

        def added(ids):
            self.titles.update(zip(ids, (item.title for item in items)))
            if start:
                self.mine.extend(ids)
                self.poll()
            self._finish_entry(len(ids), problems, start)

        self._submit(lambda *_: queue.add_items(values, options=options, status="queued" if start else "draft",
                                                auto_start=start, **batch), added, self._look_failed)

    def _finish_entry(self, count, problems, start):
        """Só sai do campo o que foi aceito."""
        self._look(False)
        self._clip = self._clipboard_link() or self._clip
        self._fill([entry.raw for entry in problems])
        one = count == 1
        text = ""
        if count and start:
            text = "1 item adicionado." if one else f"{count} itens adicionados."
        elif count:
            text = "1 item guardado na fila." if one else f"{count} itens guardados na fila."
        if problems:
            names = "; ".join(f"{(entry.raw if is_http_url(entry.raw) else Path(entry.raw).name)[:60]} ({entry.reason})" for entry in problems[:3])
            rest = f" e mais {len(problems) - 3}" if len(problems) > 3 else ""
            text = f"{text} Não adicionado: {names}{rest}.".strip()
        self.say(text, "error" if problems else "success")
        self.field.setFocus()

    # Acompanhamento

    def poll(self):
        """Uma consulta por vez. Continua com outra tela aberta, para não perder o log."""
        self._timer.stop()
        if self._observing:
            return
        current, mine = None if self._reported else self.current, list(self.mine)
        self._observing = self._submit(lambda *_: observe(current, mine), self._observed, self._poll_failed)
        if self._observing is None and not self.bridge._closing:
            self._timer.start(IDLE_MS)  # a saída pode ser desfeita

    def _poll_failed(self, exc):
        self._observing = None
        self.card.set_status(f"Sem leitura do andamento. Tentando de novo. {exc}", "error")
        self._timer.start(IDLE_MS)

    def _observed(self, snap):
        self._observing = None
        known = not self._reported
        if known and snap.job is not None and snap.job.id == self.current and snap.job.status in ("queued", "draft"):
            self._released(snap.job)
        elif snap.job is not None and snap.job.id == self.current:
            self._show(snap)
        elif known and snap.job is None:
            self._reported = True  # removido do banco
            self.window_.active_job_id = None
        for job in snap.ended:
            if not self._reported:
                break  # o fim do anterior ainda não foi todo lido
            self._forget(getattr(job, "id", job))
            if not isinstance(job, str):
                self._begin(job)
                self._show(Snapshot(job=job))
        if snap.next is not None and self._reported:
            self._begin(snap.next)
            snap.job = snap.next
            self._show(snap)
        if self._reported:
            if self.mine:
                self._start_session()
                self.card.set_title(self.titles.get(self.mine[0], "Trabalho na fila"))
                self.card.wait("Pausado. Retome na Fila." if snap.held else "Aguardando a vez.")
                self.card.button.show()
            elif self._started is not None:
                self._finish_session()
        active = not self._reported or bool(self.mine) and not snap.held
        self._timer.start(ACTIVE_MS if active else IDLE_MS)

    def _released(self, job):
        """O trabalho voltou para a fila sem terminar: a vez é de outro."""
        text = "Download pausado. Retome na Fila quando quiser." if job.paused_at else "O item voltou para a fila."
        for line in self._reader.read(job).lines:
            if line.strip(" =\n"):
                self.card.log.add(line)
        self._reported = True
        self.window_.active_job_id = None
        if self._ours:
            self.mine.append(job.id)  # no fim: os outros desta tela seguem antes
        self._stop_cpu()
        self.card.hold.hide()
        self.card.show_progress(job_progress.read(job.progress, running=False), running=False)
        self.card.set_status(text)
        self.say(text)

    def _forget(self, job_id):
        if job_id in self.mine:
            self.mine.remove(job_id)

    def _start_session(self):
        if self._started is not None:
            return
        self._started = time.monotonic()
        self.counts.clear()
        self.card.stalled.hide()
        self.card.show()
        self.card.button.show()

    def _finish_session(self):
        self._started = None
        self._stop_cpu()
        self.card.button.hide()
        self.card.hold.hide()
        self.card.stalled.hide()
        total = sum(self.counts.values())
        if total > 1:
            names = {"done": "concluídos", "skipped": "ignorados", "failed": "com falha", "cancelled": "cancelados"}
            parts = [f"{self.counts[key]} {name}" for key, name in names.items() if self.counts[key]]
            bad = self.counts["failed"]
            self.card.set_status(f"Terminado: {', '.join(parts)}." + (" Veja o motivo no log." if bad else ""),
                                 "error" if bad else "success")
            self.card.set_title(f"{total} itens")

    def _stop_cpu(self, *_):
        if self._cpu:
            self._cpu.stop()
            self._cpu = None

    def _begin(self, job):
        self._start_session()
        self.current = job.id
        self._reported = self._cancelling = False
        self._ours = job.id in self.mine
        self._forget(job.id)
        if self._cpu is None:
            self._cpu = CpuMonitor()
            self._cpu.start()
        self._reader = jobs.JobLogReader()
        self._seen = self._changed_at = None
        name = job.input_value if job.input_type == "url" else Path(job.input_value).name
        self.titles.setdefault(job.id, name)
        self.card.set_title(self.titles[job.id])
        self.card.button.setEnabled(True)
        self.card.log.add(f"──── {self.titles[job.id]}")

    def _show(self, snap):
        job = snap.job
        final = job.status in FINAL
        delta = self._reader.read(job)
        if delta.lost:
            self.card.log.add("⚠️ Parte do log se perdeu antes da leitura.")
        for line in delta.lines:
            if line.strip(" =\n"):
                self.card.log.add(line)
            title = line.removeprefix(TITLE_MARK).strip()
            if title and line.startswith(TITLE_MARK):
                self.titles[job.id] = title
                self.card.set_title(title)
        end = job.finished_at or datetime.now(job.started_at.tzinfo) if job.started_at else None
        elapsed = (end - job.started_at).total_seconds() if end else None
        cpu = self._cpu.latest if self._cpu else (None, None)
        self.card.show_progress(job_progress.read(job.progress, running=not final, cpu=cpu, elapsed=elapsed),
                                running=not final)
        if final:
            if not delta.stale and not job.log_pending:
                self._report(job)
            return
        ours = job.executor_pid == os.getpid()
        self.window_.active_job_id = job.id if ours else None
        self.card.stalled.setVisible(bool(snap.stalled))
        self.card.hold.setVisible(snap.pausable and not self._cancelling)
        self._status(job, snap, ours)

    def _status(self, job, snap, ours):
        level = "info"
        if job.cancel_requested_at is not None or self._cancelling:
            parts = ["Cancelando…"]
            self.card.button.setEnabled(False)
        elif snap.asking:
            parts = ["Aguardando sua confirmação."]
        else:
            parts = []
        if not ours:
            now = time.monotonic()
            # Outro processo grava uma cópia a cada 10 s.
            if self._seen != (job.progress, job.log_position):
                self._changed_at = None if self._seen is None else now
                self._seen = job.progress, job.log_position
            parts.append("Em outro processo" + (
                f", atualizado há {int(now - self._changed_at)} s." if self._changed_at else "."))
        if snap.stalled:
            parts.append(f"O trabalho está {snap.stalled}.")
            level = "error"
        if snap.waiting:
            parts.append("1 item aguardando a vez." if snap.waiting == 1 else f"{snap.waiting} itens aguardando a vez.")
        self.card.set_status(" ".join(parts), level)

    def _report(self, job):
        self._reported = True
        self.window_.active_job_id = None
        self.card.hold.hide()
        skipped = job.status == "done" and (job.outcome or "").startswith("skipped")
        self.counts["skipped" if skipped else job.status] += 1
        if skipped:
            text = "Ignorado: sem legenda válida no idioma pedido." if job.outcome == "skipped_no_caption" else \
                "Ignorado: já existe na Biblioteca."
            level = "info"
        elif job.status == "done":
            text, level = "Concluído.", "success"
        elif job.status == "failed":
            text, level = f"Falhou: {job.error_message or 'motivo não informado'}", "error"
        else:
            text, level = "Cancelado.", "warning"
        self.card.set_status(text, level)
        self.card.log.add(text, level)
        self.titles.pop(job.id, None)
        if job.status == "done" and not skipped:
            self._refresh_others()

    def _refresh_others(self):
        self._load_recent()
        for name in ("library", "history", "queue"):
            view = self.window_.views.get(name)
            # As telas ocultas já se atualizam quando são abertas.
            if view is not None and view.isVisible() and hasattr(view, "resync"):
                view.resync()

    # Ações do cartão

    def ask_cancel(self):
        target = self.current if not self._reported else self.mine[0] if self.mine else None
        if not target:
            return

        def decide(plan):
            if plan is None:
                return
            job, others = plan
            if not others:
                self._cancel(lambda *_: jobs.cancel_job(job.id))
                return
            self._ask("Cancelar", f"Há mais {others} {'item' if others == 1 else 'itens'} neste lote.", [
                ("Só este item", lambda: self._cancel(lambda *_: jobs.cancel_job(job.id))),
                (f"Todos os {others + 1}", lambda: self._cancel(lambda *_: queue.cancel_batch(job.batch_id))),
            ], reject="Voltar")

        self._submit(lambda *_: cancel_plan(target), decide)

    def pause(self):
        job_id = self.current
        self.card.hold.hide()
        self._submit(lambda *_: jobs.pause_download(job_id), lambda accepted: self.say(
            "Pausando o download…" if accepted else "O download já tinha terminado. O item segue até o fim."))

    def _cancel(self, service):
        def failed(exc):
            self._cancelling = False
            self.card.button.setEnabled(True)
            self._failed(exc)

        if not self._reported:
            self._cancelling = True
            self.card.button.setEnabled(False)
            self.card.set_status("Cancelando…")
        self._submit(service, lambda _: self.poll(), failed)

    def ask_terminate(self):
        job_id = self.current

        def done(ended):
            if not ended:
                self.say("Não foi possível confirmar o encerramento do trabalho.", "error")
            self.poll()

        self._ask("Encerrar trabalho", "O outro programa que executa este trabalho será encerrado.\n\nContinuar?",
                  [("Encerrar", lambda: self._submit(lambda *_: jobs.terminate_stalled_job(job_id), done))],
                  reject="Voltar")

    def open_output_folder(self):
        self._submit(lambda *_: existing_folder(settings.get_setting_value("output_dir")),
                     lambda folder: show_folder(folder, self.say))

    def save_log(self):
        content = self.card.log.content()
        name = f"transcriber_log_{datetime.now():%Y%m%d_%H%M%S}.txt"
        dialog = QFileDialog(self, "Salvar log", name)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilters(["Texto (*.txt)", "Log (*.log)", "Todos (*)"])
        dialog.setDefaultSuffix("txt")
        dialog.fileSelected.connect(lambda path: self._submit(
            lambda *_: Path(path).write_text(content, encoding="utf-8"),
            lambda _: self.say(f"Log salvo em {path}", "success")))
        dialog.open()

    def ask_erase(self):
        self._ask("Limpar log", "Limpar todo o log desta tela?", [("Limpar", self.card.log.erase)])


def create_page(window):
    return NewTranscriptionPage(window)
