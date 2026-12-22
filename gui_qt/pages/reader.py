"""Leitor: texto de uma transcrição, com busca, exportação, mídia e escolha da versão ativa."""

import re
import unicodedata
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QShortcut, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QDialogButtonBox, QFileDialog, QHBoxLayout, QMenu, QMessageBox, QPlainTextEdit, QSizePolicy,
    QTextEdit, QVBoxLayout, QWidget,
)

from app import captions, files, library
from gui_qt.models.library import SOURCES, number, source_name
from gui_qt.widgets.controls import Choice, SearchField, plain_label, push_button
from gui_qt.widgets.reader_header import Header, ReadingText, Sources

MODES = ("Original", "Aprimorada", "Estudo")
MEDIA = {"audio_path": "áudio", "video_path": "vídeo"}
FETCH = {"caption_author": "Buscar legenda do autor", "caption_auto": "Buscar legenda automática"}
MARKED = 1000  # ocorrências realçadas ao mesmo tempo, em volta da atual


class Changed(Exception):
    """O registro mostrado não é mais o que está no banco."""


# Serviços, sempre chamados pela ponte


def _read(tid, group):
    """`group`: comparação já aberta no Leitor, cujas versões não ativas também podem ser lidas."""
    detail = library.get_transcription_detail(tid)
    if not detail or detail["id"] != tid:
        raise Changed
    if not detail.get("is_effective", 1) and (not group or detail["comparison_group"] != group):
        raise Changed
    views = {}
    for mode in MODES:
        text, segments, actual = library.select_transcription_view(detail, mode)
        if mode == actual and (mode == "Original" or text.strip()):
            if mode == "Original" and segments and detail.get("source_kind") in FETCH and "\n" not in text.strip():
                text = captions.paragraphs(segments)
            # O Estudo é um texto próprio: os tempos que o acompanham são das falas da Aprimorada.
            views[mode] = (text, len(text.split()), None if mode == "Estudo" else segments)
    group = detail.get("comparison_group")
    versions = library.list_video_versions(comparison_group=group) if group else []
    media = {key: detail[key] for key in MEDIA if detail.get(key) and Path(detail[key]).is_file()}
    return detail, views, library.get_memory_status(tid), versions, media


def _check_current(detail):
    if library.get_transcription_detail(detail["id"]) != detail:
        raise Changed


def _impacts(detail):
    """A versão mostrada e, se ela for a ativa, as alternativas."""
    _check_current(detail)
    primary = library.get_delete_options(detail["id"])
    if not primary or primary["is_effective"] != detail["is_effective"]:
        raise Changed
    others = primary["alternatives"] if primary["is_effective"] else []
    others = [library.get_delete_options(other["id"]) for other in others]
    if not all(others):
        raise Changed
    return [primary, *others]


def _free(impacts):
    """Recusa já antes da pergunta. A exclusão confere de novo, com a transcrição presa."""
    if any(library.is_improving(impact["transcription_id"]) for impact in impacts):
        raise library.TranscriptionBusyError("Aprimoramento em andamento. Cancele-o antes de excluir.")
    return impacts


def _impact_text(impact):
    return (f"Transcrição nº {impact['transcription_id']} ({source_name(impact['source_kind'])})\n"
            f"Revisões: {impact['revisions']} · conversas: {impact['chat_sessions']} · "
            f"mensagens: {impact['chat_messages']} · traduções: {impact['translations']}")


# Localizar


def foldable(text):
    """Sem acentos nem maiúsculas, com as mesmas posições que o Qt conta (UTF-16)."""
    def fold(char):
        if ord(char) > 0xFFFF:
            units = char.encode("utf-16-le")
            return "".join(chr(int.from_bytes(units[i:i + 2], "little")) for i in (0, 2))
        return unicodedata.normalize("NFD", char)[0].lower()[0]

    return text.translate({ord(char): fold(char) for char in set(text)})


def occurrences(haystack, query):
    needle = foldable(unicodedata.normalize("NFC", query))
    return [match.start() for match in re.finditer(re.escape(needle), haystack)] if needle else []


class Reader(QWidget):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.bridge = page.bridge
        self.detail = None
        self.views = {}
        self.versions = []
        self.media = {}
        self.wanted = self.reading = None
        self.busy = False
        self.url = ""
        self.fetching = None  # (origem, pedido) da legenda sendo buscada
        self._absent = set()  # (link, origem) que o site disse não ter
        self._group = self._focus = None
        self._refocus = False  # a troca de origem partiu do teclado ou do clique no botão
        self._folded = ""
        self._found = []
        self._at = 0
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        def line(*widgets):
            row = QHBoxLayout()
            row.setSpacing(7)
            for widget in widgets:
                if widget is None:
                    row.addStretch()
                else:
                    row.addWidget(widget)
            return row

        self.back = push_button("Voltar", self.page.show_list, "Voltar à biblioteca")
        self.copy = push_button("Copiar", self.copy_text, "Copiar todo o texto exibido")
        self.export = push_button("Exportar ▾", self._export_menu, "Exportar o texto exibido")
        self.used = push_button("Marcar como usada", self.mark_used)
        self.review = push_button("Revisão por IA", self.open_revisions,
                                  "Corrigir o texto com a IA local e escolher o que aplicar")
        self.talk = push_button("Chat", self.open_chat, "Perguntar à IA local sobre esta transcrição")
        self.delete = push_button("Excluir", self.confirm_delete, "Excluir transcrição. A mídia é mantida")
        self.delete.setObjectName("remove")
        self.find = SearchField()
        layout.addLayout(line(self.back, None, self.talk, self.review, self.copy, self.export, self.used, self.delete))

        side = QVBoxLayout()
        side.setSpacing(4)
        self.title = plain_label(name="readerTitle", wrap=True)
        self.title.setMaximumHeight(64)
        self.channel = plain_label()
        self.revision = plain_label(name="totals", wrap=True)
        self.url_button = push_button("Abrir link", self.open_url)
        self.copy_link = push_button("Copiar link", self.copy_url)
        self.audio = push_button("Áudio", lambda: self.open_media("audio_path"), "Abrir áudio")
        self.video = push_button("Vídeo", lambda: self.open_media("video_path"), "Abrir vídeo")
        self.folder = push_button("Pasta", self.open_folder, "Abrir pasta")
        self.more = push_button("Mais ▾", self._more_menu, "Transcrever de novo, converter e apagar mídia")
        side.addStretch()
        for label in (self.title, self.channel, self.revision):
            side.addWidget(label)
        side.addStretch()
        side.addLayout(line(self.url_button, self.copy_link, self.audio, self.video, self.folder, self.more, None))
        self.header = Header(side)
        layout.addWidget(self.header)

        self.sources = Sources()
        self.sources.setAccessibleName("Origem do texto")
        self.sources.chosen.connect(self._choose_source)
        self.activate = push_button("Usar esta", lambda: self.ask_activate(), "Usar esta versão na busca, no chat e na memória")
        self.side = push_button("Comparar", self._compare, "Comparar lado a lado, com as diferenças marcadas")
        layout.addLayout(line(self.sources, None, self.side, self.activate))

        self.mode = Choice()
        self.mode.addItems(MODES)
        self.mode.setMinimumHeight(36)
        self.mode.setAccessibleName("Versão da prévia")
        self.mode.setToolTip("Texto original, aprimorado ou de estudo")
        self.mode.currentTextChanged.connect(self._render_text)
        self.find.setPlaceholderText("Localizar no texto")
        self.find.setAccessibleName("Localizar no texto")
        self.find.setToolTip("Ctrl+F. Enter vai para a próxima, Shift+Enter volta, Esc limpa.")
        self.find.setMinimumHeight(36)
        self.find.setFixedWidth(260)
        self.find.textChanged.connect(self._search)
        self.find.step.connect(self.step)
        self.count = plain_label()
        self.count.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.count.setFixedWidth(120)
        self.count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.previous = push_button("↑", lambda: self.step(True), "Ocorrência anterior (Shift+F3)")
        self.next = push_button("↓", lambda: self.step(False), "Próxima ocorrência (F3)")
        layout.addLayout(line(self.mode, None, self.count, self.find, self.previous, self.next))

        self.text = ReadingText()
        self.text.setObjectName("reading")
        self.text.setReadOnly(True)
        # Sem isto, um campo só de leitura não mostra o cursor nem anda com as setas.
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                          | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.text.setAccessibleName("Texto da transcrição")
        self.text.document().setDocumentMargin(16)
        layout.addWidget(self.text, 1)
        self.retry = push_button("Tentar de novo", self._read)
        layout.addWidget(self.retry, alignment=Qt.AlignmentFlag.AlignHCenter)
        for keys, run in (("Ctrl+F", self._focus_find), ("F3", lambda: self.step(False)),
                          ("Shift+F3", lambda: self.step(True))):
            QShortcut(keys, self, run, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def restyle(self, dark):
        self.header.restyle(dark)
        self._marks = (("#5a4a12", "#ffffff", "#ffd54f", "#1d1a10") if dark else
                       ("#ffe58a", "#142931", "#b45309", "#ffffff"))
        self._mark()

    # Leitura

    def open(self, tid):
        self._stop_fetch()
        self._refocus = any(button.hasFocus() for button in self.sources.buttons.values())
        self.wanted = tid
        self._read()

    def close_item(self):
        self._stop_fetch()
        self.wanted = self.detail = self._group = None
        self.views, self.versions, self.media = {}, [], {}
        self.find.clear()
        self.header.show_item(None)
        self._show_text("")

    def _read(self):
        self.detail = None
        self.views = {}
        self.title.setText("Carregando…")
        self.url = ""
        self.channel.clear()
        self.revision.clear()
        self._show_text("")
        self.sources.show_entries([])
        self.side.hide()
        self.activate.hide()
        self.retry.hide()
        self.set_busy(False)
        if self.reading or self.wanted is None:
            return
        tid, group = self.wanted, self._group
        request = self.bridge.submit(self, lambda *_: _read(tid, group))
        self.reading = request
        request.result.connect(lambda result: self._received(tid, result))
        request.error.connect(lambda exc: self._received(tid, None, exc))

    def _received(self, tid, result, error=None):
        self.reading = None
        if self.wanted != tid:
            if self.wanted is not None:
                self._read()
            return
        if isinstance(error, Changed):
            self.page.changed()
            return
        if error:
            self.title.setText("Não foi possível carregar a transcrição.")
            self._show_text(str(error))
            self.retry.show()
            return
        self.detail, self.views, memory, self.versions, self.media = result
        detail = self.detail
        self._group = detail.get("comparison_group")
        self.title.setText(detail.get("video_title") or "Sem título")
        self.channel.setText(detail.get("channel") or "Sem canal")
        self.url = detail.get("video_url") or ""
        self.header.show_item({
            "id": tid, "video_id": detail.get("video_id"), "duration_seconds": detail.get("duration")})
        self.page.model.update_item(
            tid, title=detail.get("video_title"), channel=detail.get("channel"),
            is_used=bool(detail.get("is_used")),
            word_count=detail.get("effective_word_count", detail.get("word_count")))
        self.mode.blockSignals(True)
        for i, name in enumerate(MODES):
            self.mode.model().item(i).setEnabled(name in self.views)
        self.mode.setCurrentIndex(1 if "Aprimorada" in self.views else 0)
        self.mode.blockSignals(False)
        self._memory = memory["label"] if memory.get("updating") or memory.get("failed") else ""
        self._show_sources()
        self._render_text()
        self._used_label()
        self.set_busy(False)
        if self._refocus and tid in self.sources.buttons:
            self.sources.buttons[tid].setFocus()
        self._refocus = False

    # Origem do texto

    def _show_sources(self):
        """As versões guardadas e, para vídeos da internet, as que ainda podem ser buscadas."""
        stored = self.versions or [self.detail]
        remote = self._url() is not None
        busy = self.fetching and self.fetching[0]
        entries = []
        for kind, name in SOURCES.items():
            same = sorted((item for item in stored if (item["source_kind"] or "whisper") == kind), key=lambda i: i["id"])
            for item in same:
                text = name + (f" nº {item['id']}" if len(same) > 1 else "")
                used = item["is_effective"] and len(stored) > 1
                entries.append((item["id"], text + (" · em uso" if used else ""),
                                "A busca, o chat e a memória usam esta versão" if item["is_effective"] else
                                "Guardada com este vídeo. A busca, o chat e a memória usam outra versão",
                                item["id"] == self.detail["id"], not busy))
            if same or not remote:
                continue
            if kind == "whisper":
                entries.append((kind, "Transcrever com Whisper",
                                "Pôr o vídeo na fila. O resultado fica como outro item da Biblioteca", False, not busy))
            elif (self.url, kind) in self._absent:
                entries.append((kind, f"Sem {name.lower()}", "O vídeo não tem esta legenda", False, False))
            elif kind == busy:
                entries.append((kind, "Cancelar busca", "Parar de buscar a legenda", False, True))
            else:
                entries.append((kind, FETCH[kind], "Buscar no site e guardar com este vídeo, sem transcrever de novo",
                                False, not busy))
        self.sources.show_entries(entries if len(entries) > 1 else [])
        self.side.setVisible(len(stored) > 1)
        self.activate.setVisible(not self.detail["is_effective"])

    def _choose_source(self, key):
        if not self.detail or self.busy:
            return
        if self.fetching:
            self._stop_fetch()
            self._show_sources()
            self.set_busy(False)
        elif key == "whisper":
            self.transcribe_again()
        elif key in FETCH:
            self._fetch(key)
        elif key != self.detail["id"]:
            self.open(key)

    def _stop_fetch(self):
        if self.fetching:
            self.fetching[1].cancel()
            self.fetching = None

    def _fetch(self, kind):
        tid = self.detail["id"]
        request = self.bridge.submit(
            self, lambda stop, _: captions.add_caption_version(tid, kind, cancel_check=stop.is_set))
        self.fetching = kind, request
        request.result.connect(self._fetched)
        request.error.connect(lambda exc: self._not_fetched(kind, exc))
        self._show_sources()
        self.set_busy(False)

    def _fetched(self, found):
        kind, _ = self.fetching
        self.fetching = None
        self._group = found["comparison_group"]
        self.page.flash(f"{source_name(kind)} guardada. A busca e o chat continuam com a versão em uso.")
        self.open(found["id"])

    def _not_fetched(self, kind, exc):
        self.fetching = None
        if getattr(exc, "absent", False):
            self._absent.add((self.url, kind))
            self.page.flash(f"Este vídeo não tem {source_name(kind).lower()}.")
        else:
            self.page.flash(f"Não foi possível buscar a legenda. {exc}")
        self._show_sources()
        self.set_busy(False)

    def _compare(self):
        tid = self.detail["id"]
        others = [item for item in self.versions if item["id"] != tid]
        if not self.detail["is_effective"] or len(others) == 1:
            self.page.show_compare(tid)
            return
        self._menu(self.side, "Comparar com", [
            (f"Com {source_name(item['source_kind'])} nº {item['id']}",
             lambda _=False, other=item["id"]: self.page.show_compare(tid, other), "") for item in others])

    def _render_text(self):
        if not self.detail:
            return
        text, words, _ = self.views[self.mode.currentText()]
        active = self.detail.get("active_revision")
        label = "Sem revisão ativa"
        if active:
            label = f"Revisão ativa nº {active['revision_number']} · {active.get('model') or '—'}"
        language = (self.detail.get("language_code") or "").upper()
        kind = self.detail.get("source_kind") or "whisper"
        heard = self.detail.get("source_language")
        if kind == "caption_auto" and heard and not captions.language_matches(heard, language):
            language += f", tradução automática de {captions.language_base(heard).upper()}"
        model = Path(self.detail.get("model") or "").name if kind == "whisper" else ""
        origin = f"Origem: {source_name(kind)}" + (f" ({model})" if model else "")
        self.revision.setText("   ·   ".join(part for part in (
            origin, f"{number(words)} palavras", language, label, self._memory) if part))
        self._show_text(text)

    def _show_text(self, text):
        self.text.setPlainText(text)
        self._folded = foldable(self.text.toPlainText())
        self._search()

    # Localizar

    def _focus_find(self):
        self.find.setFocus()
        self.find.selectAll()

    def _search(self, *_):
        self._found = occurrences(self._folded, self.find.text())
        # A partir do que está na tela, para não pular o que se está lendo.
        top = self.text.cursorForPosition(self.text.viewport().rect().topLeft()).position()
        self._at = next((i for i, start in enumerate(self._found) if start >= top), 0)
        self._mark(show=True)

    def step(self, backwards):
        if self._found:
            self._at = (self._at + (-1 if backwards else 1)) % len(self._found)
            self._mark(show=True)

    def _mark(self, show=False):
        found, length = self._found, len(foldable(unicodedata.normalize("NFC", self.find.text())))
        self.count.setText("" if not self.find.text() or not self.detail else
                           f"{number(self._at + 1)} de {number(len(found))}" if found else "Não encontrado")
        for button in (self.previous, self.next):
            button.setEnabled(len(found) > 1)
        marks = []
        first = max(0, self._at - MARKED // 2)
        for i, start in enumerate(found[first:first + MARKED], first):
            mark = QTextEdit.ExtraSelection()
            mark.cursor = QTextCursor(self.text.document())
            mark.cursor.setPosition(start)
            mark.cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
            mark.format = QTextCharFormat()
            back, ink = self._marks[2:] if i == self._at else self._marks[:2]
            mark.format.setBackground(QColor(back))
            mark.format.setForeground(QColor(ink))
            marks.append(mark)
        self.text.setExtraSelections(marks)
        if show and found:
            cursor = QTextCursor(self.text.document())
            cursor.setPosition(found[self._at])
            self.text.setTextCursor(cursor)
            self.text.ensureCursorVisible()

    def open_revisions(self):
        self.page.show_revisions(self.detail["id"])

    def open_chat(self):
        self.page.show_chat(self.detail["id"])

    # Copiar e exportar

    def copy_text(self):
        if self.detail:
            QApplication.clipboard().setText(self.views[self.mode.currentText()][0])
            self.page.flash("Texto copiado.")

    def _menu(self, button, name, actions):
        """actions: [(texto, ação ou None, motivo)]; None separa."""
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setAccessibleName(name)
        menu.setToolTipsVisible(True)
        for entry in actions:
            if entry is None:
                menu.addSeparator()
                continue
            text, run, reason = entry
            action = menu.addAction(text)
            action.setEnabled(run is not None)
            action.setToolTip(reason)
            if run:
                action.triggered.connect(run)
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _export_menu(self):
        timed = bool(self.views[self.mode.currentText()][2])
        self._menu(self.export, "Exportar", [
            (f"{name} (.{kind})",
             (lambda _=False, kind=kind: self.ask_export(kind)) if timed or kind not in library.TIMED_FORMATS else None,
             "" if timed or kind not in library.TIMED_FORMATS else "Esta versão não tem os tempos das falas")
            for kind, name in library.EXPORT_FORMATS.items()])

    def ask_export(self, kind):
        mode = self.mode.currentText()
        text, _, segments = self.views[mode]
        title = self.detail.get("video_title") or "transcricao"
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f\s]+', " ", title)[:80].strip(" .") or "transcricao"
        dialog = QFileDialog(self, "Exportar transcrição")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilter(f"{library.EXPORT_FORMATS[kind]} (*.{kind})")
        dialog.setDefaultSuffix(kind)
        dialog.setDirectory(self.page.export_folder or
                            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation))
        dialog.selectFile(f"{name} - {mode.lower()}.{kind}")

        def chosen(path):
            # Um nome digitado com outra extensão não muda o formato pedido.
            path = path if path.lower().endswith(f".{kind}") else f"{path}.{kind}"
            self.page.export_folder = str(Path(path).parent)
            self._action(lambda *_: library.export_text(path, text, segments, title), exported)

        def exported(path):
            self.set_busy(False)
            self.page.flash(f"Exportado: {path.name}")

        dialog.fileSelected.connect(chosen)
        dialog.open()

    # Link e mídia

    def _url(self):
        url = QUrl(self.url, QUrl.ParsingMode.StrictMode)
        if url.isValid() and url.scheme() in ("http", "https") and url.host():
            return url
        return None

    def open_url(self):
        url = self._url()
        if url and not QDesktopServices.openUrl(url):
            self.page.flash("Não foi possível abrir o link.")

    def copy_url(self):
        QApplication.clipboard().setText(self.url)
        self.page.flash("Link copiado.")

    def _open_file(self, path):
        if not path.exists():
            self.page.flash("O arquivo não está mais na pasta.")
            self.media = {key: value for key, value in self.media.items() if Path(value).is_file()}
            self.set_busy(self.busy)
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.absolute()))):
            self.page.flash("Nenhum aplicativo abriu este arquivo.")

    def open_media(self, key):
        self._open_file(Path(self.media[key]))

    def open_folder(self):
        self._open_file(Path(self.media.get("video_path") or self.media["audio_path"]).parent)

    def _more_menu(self):
        self._menu(self.more, "Mais ações", [
            ("Transcrever de novo", self.transcribe_again, "Pôr a mídia na fila. Esta transcrição é mantida"),
            *((f"Converter {name}…", (lambda _=False, key=key: self.convert(key)) if key in self.media else None,
               "Abrir em Converter mídia. O arquivo original é mantido" if key in self.media else
               f"O {name} não foi guardado ou não está mais na pasta") for key, name in MEDIA.items()),
            None,
            *((f"Apagar {name}…", (lambda _=False, key=key: self.ask_erase(key)) if key in self.media else None,
               "Apagar o arquivo do disco. O texto é mantido" if key in self.media else
               f"O {name} não foi guardado ou não está mais na pasta") for key, name in MEDIA.items())])

    def transcribe_again(self):
        tid = self.detail["id"]

        def queued(job_id):
            self.set_busy(False)
            page = self.page.window_.navigate("queue")
            if hasattr(page, "reveal"):
                page.reveal(job_id, "Item na fila. Use Processar fila para iniciar.")

        self._action(lambda *_: library.retranscribe(tid), queued)

    def convert(self, key):
        page = self.page.window_.navigate("convert")
        if hasattr(page, "add_files"):
            page.add_files([self.media[key]])

    def ask_erase(self, key):
        path, name = self.media[key], MEDIA[key]

        def found(users):
            self.set_busy(False)
            if not self.isVisible():
                return
            text = (f"O arquivo será apagado do disco:\n{path}\n\nOs textos, as revisões e as conversas são mantidos. "
                    f"Não é possível desfazer.\n\nTranscrições que usam este arquivo: {number(len(users))}")
            listed = [f"nº {user['transcription_id']} — {' '.join((user['title'] or 'Sem título').split())}" for user in users]
            ids = [user["transcription_id"] for user in users]
            self._ask(f"Apagar {name}?", text, [(f"Apagar {name}", lambda: self._erase(path, name, ids))], listed)

        self._action(lambda *_: files.find_transcriptions_using_media(path), found)

    def _erase(self, path, name, ids):
        def erased(_):
            self.set_busy(False)
            self.page.flash(f"O {name} foi apagado. O texto continua aqui.")
            if self.detail:
                self.open(self.detail["id"])

        self._action(lambda *_: files.delete_media_file(path, confirmed_transcription_ids=ids), erased)

    # Uso, versão ativa e exclusão

    def _used_label(self):
        name = "Desmarcar como usada" if self.detail.get("is_used") else "Marcar como usada"
        self.used.setText(name)
        self.used.setAccessibleName(name)
        self.used.setToolTip(name)

    def set_busy(self, busy):
        if busy and not self.busy:
            self._focus = QApplication.focusWidget()
        self.busy = busy
        ready = bool(self.detail) and not busy
        self.back.setEnabled(not busy)
        for button in (self.mode, self.copy, self.export, self.sources, self.find):
            button.setEnabled(ready)
        # Durante a busca de uma legenda dá para ler, mas não para mudar a transcrição.
        steady = ready and not self.fetching
        for button in (self.delete, self.more, self.activate, self.side, self.review, self.talk):
            button.setEnabled(steady)
        # Marcar como usada vale para o que a Biblioteca mostra.
        self.used.setEnabled(steady and bool(self.detail["is_effective"]))
        self.url_button.setEnabled(self._url() is not None and not busy)
        for button, name in ((self.url_button, "Abrir link"), (self.copy_link, "Copiar link")):
            button.setToolTip(f"{name}: {self.url}" if self.url else name)
        self.copy_link.setEnabled(ready and bool(self.url))
        for button, key in ((self.audio, "audio_path"), (self.video, "video_path")):
            name = MEDIA[key]
            button.setEnabled(ready and key in self.media)
            button.setToolTip(f"Abrir {name}" if key in self.media or not self.detail else
                              f"O {name} não foi guardado ou não está mais na pasta")
        self.folder.setEnabled(ready and bool(self.media))
        if not busy and self._focus:
            # Desativar o botão acionado tira o foco dele.
            if self._focus.isVisible() and self._focus.isEnabled() and self.isAncestorOf(self._focus):
                self._focus.setFocus()
            self._focus = None

    def _action(self, service, done):
        self.set_busy(True)
        request = self.bridge.submit(self, service)
        request.result.connect(done)
        request.error.connect(self._action_error)

    def _action_error(self, exc):
        self.set_busy(False)
        if isinstance(exc, Changed):
            self.page.changed()
        elif isinstance(exc, library.TranscriptionBusyError):
            self.page.flash(str(exc))
        elif isinstance(exc, files.MediaInUseByJobError):
            self.page.flash("A mídia está em uso por um item da fila. Espere ou remova o item.")
        elif isinstance(exc, files.MediaConfirmationRequiredError):
            self.page.flash("As transcrições que usam este arquivo mudaram. Confira a lista e tente de novo.")
        else:
            self.page.flash(f"Não foi possível concluir. {exc}")

    def mark_used(self):
        detail = self.detail
        tid = detail["id"]

        def mark(*_):
            _check_current(detail)
            return library.set_transcription_used(tid, not detail.get("is_used"))

        def marked(used):
            detail["is_used"] = used
            self.page.model.update_item(tid, is_used=used)
            self._used_label()
            self.set_busy(False)
            self.page.flash("Marcada como usada." if used else "Uso desmarcado.")

        self._action(mark, marked)

    def ask_activate(self, tid=None):
        """`tid`: outra versão do mesmo grupo, escolhida na comparação."""
        tid = tid or self.detail["id"]
        active = next((item for item in self.versions if item["is_effective"]), None)
        if active and active["has_approved_revision"]:
            self._ask("Trocar a versão ativa?",
                      f"A versão ativa, nº {active['id']}, tem uma revisão aprovada. Ela continua guardada, mas a "
                      "busca, o chat e a memória passam a usar esta versão.",
                      [("Usar esta versão", lambda: self._activate(tid))])
        else:
            self._activate(tid)

    def _activate(self, tid):
        group, seen = self._group, self.versions

        def switch(*_):
            if library.list_video_versions(comparison_group=group) != seen:
                raise Changed
            return library.switch_active_version(tid)

        def switched(_):
            self.set_busy(False)
            self.page.resync()
            self.page.flash("Versão ativa trocada.")
            self.open(tid)

        self._action(switch, switched)

    def _ask(self, title, text, choices, listed=()):
        """choices: [(rótulo, ação)]. Fechar a caixa não faz nada. `listed`: linhas mostradas inteiras, com rolagem."""
        box = QMessageBox(self)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle(title)
        box.setAccessibleName(title)
        box.setText(text)
        role = QMessageBox.ButtonRole
        actions = {box.addButton(name, role.ActionRole): run for name, run in choices}
        cancel = box.addButton("Cancelar", role.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        for button in box.buttons():
            button.setAccessibleName(button.text())

        def decide():
            run = actions.get(box.clickedButton())
            if run and self.detail:
                run()

        box.finished.connect(decide)
        if listed:
            lines = QPlainTextEdit("\n".join(listed), box, readOnly=True, tabChangesFocus=True)
            lines.setAccessibleName("Transcrições que usam este arquivo")
            lines.setMinimumWidth(420)
            lines.setFixedHeight(lines.fontMetrics().lineSpacing() * (min(len(listed), 8) + 2))
            grid, buttons = box.layout(), box.findChild(QDialogButtonBox)
            row = grid.rowCount()
            grid.addWidget(lines, row, 0, 1, -1)
            grid.addWidget(buttons, row + 1, 0, 1, -1)
        box.open()

    def confirm_delete(self):
        detail = self.detail
        self._action(lambda *_: _free(_impacts(detail)), self._ask_delete)

    def _ask_delete(self, impacts, all_versions=False):
        self.set_busy(False)
        if not self.isVisible():  # O usuário foi para outra tela durante a consulta.
            return
        targets = impacts if all_versions else impacts[:1]
        ids = [target["transcription_id"] for target in targets]
        lines = [self.title.text()[:130], *map(_impact_text, targets), "Os arquivos de mídia serão mantidos."]
        if self.detail.get("active_revision"):
            lines.append("A revisão aprovada desta transcrição também será excluída.")
        if not self.detail["is_effective"]:
            lines.append("Esta não é a versão ativa. A versão ativa não muda.")
        if all_versions or len(impacts) == 1:
            mode = "delete_all" if all_versions else "single"
            choices = [("Confirmar exclusão de todas" if all_versions else "Excluir",
                        lambda: self._delete(impacts, mode, None, ids))]
        else:
            lines.append("Esta é a versão ativa. Escolha a versão que ficará ativa ou exclua todas.")
            choices = [(f"Ativar nº {other['transcription_id']} e excluir esta",
                        lambda tid=other["transcription_id"]: self._delete(impacts, "swap_and_delete", tid, ids))
                       for other in impacts[1:]]
            choices.append(("Excluir todas…", lambda: self._ask_delete(impacts, True)))
        self._ask("Excluir todas as versões?" if all_versions else "Excluir transcrição?", "\n\n".join(lines), choices)

    def _delete(self, impacts, mode, alt_id, ids):
        detail = self.detail
        active = next((item["id"] for item in self.versions if item["is_effective"]), None)

        def remove(*_):
            if _impacts(detail) != impacts:
                raise Changed
            return library.delete_version(detail["id"], mode=mode,
                                          activate_alternative_id=alt_id, confirmed_ids=ids)

        def removed(result):
            self.set_busy(False)
            if not (result.get("deleted") or result.get("deleted_ids")):
                self.page.changed()
                return
            if not detail["is_effective"]:
                self.page.flash("Versão excluída. A ativa não mudou.")
                self.open(active)
                return
            self.page.show_list()
            self.page.resync()
            self.page.flash("Versões excluídas." if mode == "delete_all" else "Transcrição excluída.")

        self._action(remove, removed)
