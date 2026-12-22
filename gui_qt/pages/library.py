"""Biblioteca. Serviços e conferência de dados sempre executados pela ponte."""

from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, QTimer, Qt
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget

from app import library
from gui_qt.theme import DARK
from gui_qt.models.library import LibraryModel, PAGE_SIZE, number
from gui_qt.pages.chat import Chat
from gui_qt.pages.compare import Compare
from gui_qt.pages.reader import Reader
from gui_qt.pages.revisions import Revisions
from gui_qt.widgets.controls import Choice, SearchField, plain_label, push_button
from gui_qt.widgets.library_view import LibraryView

LANGUAGES = {
    "": "Todos os idiomas", "pt": "Português", "en": "Inglês", "es": "Espanhol",
    "fr": "Francês", "de": "Alemão", "it": "Italiano", "ja": "Japonês",
    "zh": "Chinês", "ru": "Russo", "ko": "Coreano",
}


def _ids(items):
    return [item["id"] for item in items]


def _load(stop, filters, boundary, offset, total, target):
    """Lê o próximo trecho, ou tudo até target se a posição conhecida mudou.

    A página vem na mesma consulta que o trecho anterior a ela: uma inserção ou
    exclusão entre as duas não pode repetir nem pular itens. Uma só consulta
    também leva ao fim da lista sem refazer a busca a cada 50 itens.
    """
    if boundary:
        start = offset - len(boundary)
        part = library.query_transcriptions(**filters, limit=target - start, offset=start)
        rows = part["items"]
        known = len(boundary)
        if part["total"] == total and len(rows) > known and _ids(rows[:known]) == _ids(boundary):
            return rows[known:], total, None
    for _ in range(3):
        if stop.is_set():
            return None
        page = library.query_transcriptions(**filters, limit=target, offset=0)
        # Total e itens são lidos em comandos separados pelo serviço.
        if len(page["items"]) == min(page["total"], target):
            return page["items"], page["total"], library.library_stats()
    raise RuntimeError("A biblioteca está mudando. Tente de novo.")


class LibraryPage(QWidget):
    def __init__(self, window, *, cover_provider=None):
        super().__init__(window)
        self.window_ = window
        self.bridge = window.bridge
        self.model = LibraryModel(self)
        self._loading = None
        self._jump = self._shown = False
        self.export_folder = None  # a última usada, enquanto o aplicativo está aberto
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self.refresh)
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.deck = QStackedWidget()
        root.addWidget(self.deck, 1)
        self._build_list(cover_provider)
        self.reader = Reader(self)
        self.deck.addWidget(self.reader)
        self.revisions = Revisions(self)
        self.deck.addWidget(self.revisions)
        self.chat = Chat(self)
        self.deck.addWidget(self.chat)
        self.compare = Compare(self)
        self.deck.addWidget(self.compare)
        self.notice = plain_label()
        self.notice.setObjectName("noticeLibrary")
        self.notice.hide()
        self._flash_timer.timeout.connect(self.notice.hide)
        root.addWidget(self.notice)
        window.installEventFilter(self)
        self._style(window.theme)

    def _build_list(self, provider):
        self.browser = QWidget()
        self.deck.addWidget(self.browser)
        layout = QVBoxLayout(self.browser)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        bar = QHBoxLayout()
        bar.setSpacing(7)
        self.search = SearchField()
        self.search.setPlaceholderText("Buscar título, canal, arquivo ou texto")
        self.search.setAccessibleName("Buscar transcrições")
        self.search.setToolTip("Buscar em título, canal, nome do arquivo e conteúdo. Esc limpa a busca.")
        self.search.setMinimumHeight(38)
        self.clear = push_button("Limpar", self.search.clear, "Limpar busca (Esc)")
        self.clear.setEnabled(False)
        self.language = Choice()
        self.language.setAccessibleName("Filtrar por idioma")
        self.language.setToolTip("Filtrar por idioma")
        for code, name in LANGUAGES.items():
            self.language.addItem(name, code)
        self.language.setMinimumHeight(38)
        self.cards = push_button("Cartões", lambda: self.set_mode(True), "Mostrar cartões")
        self.compact = push_button("Lista", lambda: self.set_mode(False), "Mostrar lista compacta")
        for button in (self.cards, self.compact):
            button.setCheckable(True)
        self.cards.setChecked(True)
        bar.addWidget(self.search, 1)
        for widget in (self.clear, self.language, self.cards, self.compact):
            bar.addWidget(widget)
        layout.addLayout(bar)
        line = QHBoxLayout()
        self.stats = plain_label()
        self.stats.setObjectName("totals")
        self.reload = push_button("Atualizar", self.resync, "Atualizar biblioteca")
        line.addWidget(self.stats, 1)
        line.addWidget(self.reload)
        layout.addLayout(line)
        self.view = LibraryView(self)
        self.view.delegate.cover_provider = provider
        self.view.setModel(self.model)
        layout.addWidget(self.view, 1)
        self.view.clicked.connect(self.open_index)
        self.view.activated.connect(self.open_index)
        self.view.more.connect(self._more)
        self.view.last.connect(self._last)
        self.search.textChanged.connect(self._typing)
        self.search.returnPressed.connect(self.refresh)
        self.language.currentIndexChanged.connect(self.refresh)
        QShortcut("Ctrl+F", self.browser, self.search.setFocus,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.message = plain_label()
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        self.message.setObjectName("empty")
        self.retry = push_button("Tentar de novo", self.resync)
        layout.addWidget(self.message, 1)
        layout.addWidget(self.retry, alignment=Qt.AlignmentFlag.AlignHCenter)
        self._state("Carregando biblioteca…")

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange):
            if self._theme != watched.theme:
                self._style(watched.theme)
        return False

    def _style(self, theme):
        self._theme = theme
        dark = theme == DARK
        self.view.delegate.dark = dark
        panel, line, muted, danger = (("#16272b", "#40585b", "#b5cbcf", "#ffacaa") if dark else
                                     ("#ffffff", "#cfdfdc", "#465e64", "#a32729"))
        accent = "#64e7c5" if dark else "#006a55"
        tint = "#1b413e" if dark else "#dcf4eb"
        self.setStyleSheet(f"""
            QPushButton, QLineEdit, QComboBox, QPlainTextEdit {{
                border: 1px solid {line}; border-radius: 8px; background: {panel};
                padding: 5px 10px; font-size: 14px; }}
            QPushButton {{ text-align: center; color: {muted}; }}
            QComboBox::drop-down {{ border: none; width: 24px; }}
            QComboBox QAbstractItemView {{ background: {panel}; selection-background-color: {tint};
                selection-color: {accent}; padding: 5px; }}
            QScrollBar:vertical {{ border: none; background: transparent; width: 11px; }}
            QScrollBar::handle:vertical {{ background: {line}; border-radius: 5px; min-height: 30px; }}
            QScrollBar::handle:vertical:hover {{ background: {muted}; }}
            QScrollBar::sub-line:vertical, QScrollBar::add-line:vertical {{ height: 0px; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
            QPushButton:hover, QPushButton:checked {{ background: {tint}; color: {accent}; }}
            QPushButton:checked {{ font-weight: bold; }}
            Sources QPushButton:checked {{ font-weight: normal; border-color: {accent}; }}
            QPushButton:disabled {{ color: {muted}; background: transparent; }}
            QPushButton#remove {{ color: {danger}; }}
            LibraryView {{ background: transparent; border: 2px solid transparent; }}
            QPushButton:focus, QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{ border: 2px solid {accent}; }}
            #previewTitle {{ font-size: 20px; font-weight: bold; }}
            #readerTitle {{ font-size: 23px; font-weight: 800; }}
            #totals {{ font-size: 14px; color: {muted}; }}
            #noticeLibrary {{ color: {accent}; font-weight: bold; padding: 4px; }}
            #reading {{ font-size: 16px; padding: 0px; }}
            #empty {{ color: {muted}; font-size: 17px; }}
        """)
        self.view.viewport().update()
        self.reader.restyle(dark)
        self.revisions.restyle(dark)
        self.chat.restyle(dark)
        self.compare.restyle(dark)

    def showEvent(self, event):
        super().showEvent(event)
        # Restaurar a janela minimizada não é uma nova visita à tela.
        if event.spontaneous():
            return
        if not self._shown:
            self._shown = True
            self.refresh()
        elif not self.reader.busy and not self._debounce.isActive():
            self.resync()

    def closeEvent(self, event):
        self._debounce.stop()
        self._flash_timer.stop()
        self.reader.wanted = None
        super().closeEvent(event)

    def flash(self, text):
        self.notice.setText(text)
        self.notice.show()
        self._flash_timer.start(3000)

    def _state(self, message="", error=False):
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self.view.setVisible(not message)
        self.retry.setVisible(error)

    def set_mode(self, cards):
        index = self.view.currentIndex()
        if not index.isValid() or not self.view.visualRect(index).intersects(self.view.viewport().rect()):
            index = self.view.indexAt(QPoint(self.view.gridSize().width() // 2, 20))
        self.cards.setChecked(cards)
        self.compact.setChecked(not cards)
        self.view.cards = cards
        self.view.reflow()
        if index.isValid():
            self.view.scrollTo(index)

    def _typing(self, value):
        self.clear.setEnabled(bool(value))
        self._cancel_load()
        self._state("Buscando…")
        self._debounce.start()

    def _cancel_load(self):
        self._jump = False
        if self._loading:
            self._loading.cancel()
            self._loading = None

    def refresh(self):
        """Nova consulta, do início."""
        self._debounce.stop()
        self._cancel_load()
        self._state("Carregando…")
        self.stats.clear()
        self.model.replace([], 0)
        self._load()

    def resync(self):
        """Relê o que já estava carregado, sem perder posição nem seleção."""
        if not self.model.rowCount():
            self.refresh()
            return
        self._debounce.stop()
        self._cancel_load()
        self._load(again=True)

    def _more(self):
        if (not self._loading and not self._debounce.isActive()
                and self.model.rowCount() < self.model.total and self.view.isVisible()):
            self._load()

    def _last(self):
        self._jump = True
        if self.model.rowCount() < self.model.total:
            self._more()
        else:
            self._select_last()

    def _select_last(self):
        self._jump = False
        self.view.setCurrentIndex(self.model.index(self.model.rowCount() - 1))
        self.view.scrollToBottom()

    def _load(self, again=False):
        filters = dict(query=self.search.text().strip(), language=self.language.currentData())
        offset, total = self.model.rowCount(), self.model.total
        boundary = [] if again else self.model.items[-PAGE_SIZE:]
        target = total if self._jump else max(offset, PAGE_SIZE) if again else offset + PAGE_SIZE
        self.retry.hide()
        try:
            request = self.bridge.submit(
                self, lambda stop, _: _load(stop, filters, boundary, offset, total, target),
                key="library",
            )
        except RuntimeError:  # A espera da busca terminou com a janela já fechando.
            return
        self._loading = request
        request.result.connect(self._loaded)
        request.error.connect(self._load_error)

    def _loaded(self, result):
        self._loading = None
        rows, total, stats = result
        if stats is None:
            if any(self.model.item(row["id"]) for row in rows):
                self._load(again=True)
                return
            self.model.append(rows)
        else:
            self._replace(rows, total)
            words = number(stats["total_words"])
            hours = f"{stats['total_duration_hours']:.1f}".replace(".", ",")
            count = number(stats["total_transcriptions"])
            summary = f"{count} transcrições   ·   {words} palavras   ·   {hours} h"
            if self.search.text().strip() or self.language.currentData():
                summary = f"{number(total)} resultados   /   {summary}"
            self.stats.setText(summary)
        if total:
            self._state()
            if self._jump:
                if self.model.rowCount() >= total:
                    self._select_last()
                else:
                    self._load()
            else:
                # Uma tela alta pode não encher com 50 itens nem gerar rolagem.
                QTimer.singleShot(0, self.view, self.view.check_end)
        elif stats["total_transcriptions"]:
            self._state("Nada encontrado. Tente outro termo ou idioma.")
        else:
            self._state("Sem transcrições. Use Nova transcrição para começar.")

    def _replace(self, rows, total):
        index = self.view.currentIndex()
        index_row, current = index.row(), index.data(Qt.ItemDataRole.UserRole)
        position = self.view.verticalScrollBar().value()
        self.model.replace(rows, total)
        if current:
            flag = QItemSelectionModel.SelectionFlag
            row = self.model.row(current["id"])
            if row is None:  # Só mantém o ponto de navegação, sem selecionar o vizinho.
                self.view.selectionModel().setCurrentIndex(
                    self.model.index(min(index_row, len(rows) - 1)), flag.NoUpdate)
            else:
                self.view.selectionModel().setCurrentIndex(self.model.index(row), flag.ClearAndSelect)
        if position:
            self.view.doItemsLayout()
            self.view.verticalScrollBar().setValue(position)

    def _load_error(self, exc):
        self._loading = None
        self._jump = False
        if self.model.rowCount():
            # O que já foi lido continua útil.
            self.retry.show()
            self.flash(f"Não foi possível continuar a leitura. {exc}")
        else:
            self._state(f"Não foi possível carregar a biblioteca.\n{exc}", True)

    def open_index(self, index):
        if not index.isValid() or self.reader.busy:
            return
        item = index.data(Qt.ItemDataRole.UserRole)
        if not item or self.reader.wanted == item["id"]:
            return
        self.view.setCurrentIndex(index)
        self.deck.setCurrentWidget(self.reader)
        self.reader.back.setFocus()
        self.reader.open(item["id"])

    def show_revisions(self, tid):
        self.deck.setCurrentWidget(self.revisions)
        self.revisions.back.setFocus()
        self.revisions.open(tid)

    def show_chat(self, tid):
        self.deck.setCurrentWidget(self.chat)
        self.chat.question.setFocus()
        self.chat.open(tid)

    def show_compare(self, tid, other=None):
        self.deck.setCurrentWidget(self.compare)
        self.compare.back.setFocus()
        self.compare.open(tid, other)

    def show_reader(self, changed):
        """Volta das revisões, do chat ou da comparação. `changed`: o texto em uso pode ser outro."""
        button = {self.chat: self.reader.talk, self.compare: self.reader.side}.get(
            self.deck.currentWidget(), self.reader.review)
        self.deck.setCurrentWidget(self.reader)
        button.setFocus()
        if changed:
            self.reader.open(self.reader.wanted)
            self.resync()

    def show_list(self):
        leaving = self.deck.currentWidget() is not self.browser and self.isVisible()
        self.reader.close_item()
        self.deck.setCurrentWidget(self.browser)
        if leaving:
            (self.view if self.view.isVisible() else self.search).setFocus()

    def changed(self):
        self.show_list()
        self.resync()
        self.flash("A transcrição mudou ou foi removida. Confira a biblioteca atualizada.")


def create_page(window):
    return LibraryPage(window)
