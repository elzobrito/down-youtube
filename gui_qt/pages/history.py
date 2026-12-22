"""Histórico: tudo o que já foi processado, com busca e reprocessamento."""

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QLineEdit

from app import conversion, history, jobs, queue
from gui_qt import theme
from gui_qt.models.library import number
from gui_qt.models.rows import Row, RowsModel
from gui_qt.widgets.job_card import action, plain
from gui_qt.widgets.page import CardPage
from gui_qt.widgets.rows_view import RowsView

PAGE_SIZE = 100


def local_moment(value):
    """O SQLite grava created_at em UTC."""
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value or "")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%d/%m/%Y %H:%M")


def source(item):
    url = item["url"] or ""
    return url if url.startswith(("http://", "https://")) else item["input_path"] or url


def describe(item):
    status = item["status"] or ""
    converted = item["operation"] == "convert"
    if status == "sucesso":
        state, level = ("Convertida" if converted else "Concluída"), "success"
    elif status.startswith("skipped"):
        state, level = "Ignorada", "info"
    elif status == "cancelado":
        state, level = "Cancelada", "info"
    else:
        state, level = "Falhou", "error"
    origin = source(item)
    detail = item["error_message"] or "Motivo não informado" if level == "error" else \
        "Já existia na Biblioteca" if status == "skipped_duplicate" else origin
    title = item["title"] or Path(origin).name or "Sem título"
    return Row(item["id"], title, detail, state, level, local_moment(item["created_at"]), data=item)


def read(query, limit, offset):
    page = history.list_history(query=query, limit=limit, offset=offset)
    return [describe(item) for item in page["items"]], page["total"]


def inspect(item):
    """O que dá para fazer com o registro. Consulta o disco."""
    return (history.build_reprocess_request(item["id"]),
            *(bool(item[key]) and Path(item[key]).is_file() for key in ("audio_path", "video_path", "output_file")))


def conversion_options(entry):
    """As opções do trabalho original; sem ele, o que ficou no registro."""
    job = jobs.get_job(entry["job_id"]) if entry["job_id"] else None
    if job is not None and job.options:
        options = dict(job.options)
    else:
        details = entry["details"]
        options = {
            "profile": details.get("profile"), "target_container": details.get("target_container"),
            "allow_reencode": details.get("uses_copy") is False,
            "confirm_discard_streams": bool(details.get("discarded_streams")),
        }
        if entry["output_file"]:
            options["output_dir"] = str(Path(entry["output_file"]).parent)
    return {**options, "output_name": None, "on_collision": "rename"}


def reprocess(history_id):
    """Devolve (ID do novo item, arquivo de uma conversão já iniciada) ou levanta ValueError com o motivo."""
    request = history.build_reprocess_request(history_id)
    if not request["available"]:
        raise ValueError(request["reason"])
    if request["operation"] == "convert":
        options = conversion_options(history.get_history_entry(history_id))
        return conversion.enqueue_conversion(request["input_path"], options=options), request["input_path"]
    value = request.get("url") or request["input_path"]
    return queue.add_item(value, input_type=request["input_type"]), ""


def transcribe_result(path):
    if not Path(path).is_file():
        raise ValueError("O arquivo convertido não está mais na pasta.")
    return queue.add_item(path, input_type="local"), ""


class HistoryPage(CardPage):
    def __init__(self, window):
        super().__init__(window)
        self._loading = None
        self._checked = None  # (ID, resultado de inspect)
        self._busy = False
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self.reload)
        self._build()
        self.restyle(window.theme)
        self._select()

    def _build(self):
        head = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar por título, link, arquivo ou erro")
        self.search.setAccessibleName("Buscar no histórico")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumHeight(38)
        self.search.textChanged.connect(lambda _: self._debounce.start())
        self.refresh = action("Atualizar", self.resync)
        self.clear = action("Limpar histórico", self.ask_clear, "Apagar os registros. Nenhum arquivo é apagado")
        head.addWidget(self.search, 1)
        head.addWidget(self.refresh)
        head.addWidget(self.clear)
        self.body.addLayout(head)
        self.summary = plain("muted")
        self.body.addWidget(self.summary)
        self.body.addWidget(self.notice)
        self.notice.hide()
        self.empty = QLabel()
        self.empty.setObjectName("muted")
        self.empty.hide()
        self.body.addWidget(self.empty)
        self.model = RowsModel(self)
        self.list = RowsView(self, "Histórico. Pressione Enter para reprocessar.")
        self.list.setModel(self.model)
        self.list.changed.connect(self._select)
        self.list.menu.connect(self._menu)
        self.list.more.connect(self.load_more)
        self.list.doubleClicked.connect(lambda _: self.reprocess())
        self.list.shortcut("Return", self.reprocess)
        self.list.shortcut("Enter", self.reprocess)
        self.list.shortcut("Ctrl+C", self.copy)
        self.body.addWidget(self.list, 1)
        tools = QHBoxLayout()
        self.again = action("Reprocessar", self.reprocess, "Pôr na fila de novo")
        self.again.setObjectName("primary")
        self.copy_button = action("Copiar link", self.copy, "Copiar o link ou caminho (Ctrl+C)")
        self.audio = action("Abrir áudio", lambda: self.open("audio_path"))
        self.video = action("Abrir vídeo", lambda: self.open("video_path"))
        self.result = action("Transcrever resultado", self.transcribe_result, "Pôr o arquivo convertido na fila")
        self.reason = plain("muted")
        tools.addWidget(self.again)
        tools.addWidget(self.reason, 1)
        for button in (self.result, self.copy_button, self.audio, self.video):
            tools.addWidget(button)
        self.body.addLayout(tools)

    def restyle(self, value):
        super().restyle(value)
        self.list.delegate.dark = value == theme.DARK
        self.list.viewport().update()

    # Leitura

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous():
            self.resync()

    def reload(self):
        """Outra busca: volta ao início."""
        self._load(PAGE_SIZE, top=True)

    def resync(self):
        """Mantém o que já foi carregado e a posição."""
        self._load(max(PAGE_SIZE, len(self.model.rows)))

    def _load(self, limit, top=False):
        query = self.search.text().strip()

        def loaded(result):
            self._loading = None
            rows, total = result
            self.list.show_rows(rows, total)
            if top:
                self.list.scrollToTop()
            self._describe_total(query)
            self._checked = None
            self._select()
            self.list.check_end()

        self._loading = self.call(lambda *_: read(query, limit, 0), loaded, self._load_failed, key="load")

    def load_more(self):
        first = len(self.model.rows)
        if self._loading or first >= self.model.total:
            return
        query = self.search.text().strip()

        def loaded(result):
            self._loading = None
            rows, total = result
            if total != self.model.total:
                self.resync()  # um registro novo desloca as páginas
                return
            self.model.append(rows)
            QTimer.singleShot(0, self.list, self.list.check_end)

        self._loading = self.call(lambda *_: read(query, PAGE_SIZE, first), loaded, self._load_failed, key="load")

    def _load_failed(self, exc):
        self._loading = None
        self.failed(exc)

    def _describe_total(self, query):
        total = self.model.total
        self.summary.setText("" if not total else f"{number(total)} {'registro' if total == 1 else 'registros'}")
        self.empty.setText(f"Nada encontrado para “{query}”." if query else
                           "Nada por aqui ainda. O que você processar aparece nesta tela.")
        self.empty.setVisible(not total)
        self.list.setVisible(bool(total))
        self.clear.setEnabled(bool(total) or bool(query))

    # Seleção

    def _item(self):
        rows = self.list.selected()
        return rows[0].data if rows else None

    def _select(self):
        item = self._item()
        known = self._checked if item and self._checked and self._checked[0] == item["id"] else None
        request, audio, video, output = known[1] if known else (None, False, False, False)
        converted = bool(item and item["operation"] == "convert")
        self.again.setEnabled(bool(request and request["available"]) and not self._busy)
        self.reason.setText(request["reason"] if request and not request["available"] else "")
        self.reason.setToolTip(self.reason.text())
        self.copy_button.setEnabled(bool(item and source(item)))
        for button, found, key in ((self.audio, audio, "áudio"), (self.video, video, "vídeo")):
            button.setEnabled(found)
            button.setToolTip(f"Abrir {key}" if found else f"O {key} não foi guardado ou não está mais na pasta")
            button.setVisible(not converted)
        self.result.setVisible(converted)
        self.result.setEnabled(output and not self._busy)
        self.result.setToolTip("Pôr o arquivo convertido na fila" if output else
                               "O arquivo convertido não está mais na pasta")
        if item and not known:
            def checked(result):
                self._checked = item["id"], result
                self._select()

            self.call(lambda *_: inspect(item), checked, key="inspect")

    def _menu(self, menu):
        for button in (self.again, self.result, self.copy_button, self.audio, self.video):
            if not button.isHidden():
                menu.addAction(button.text(), button.click).setEnabled(button.isEnabled())

    # Ações

    def reprocess(self):
        self._enqueue(lambda item: reprocess(item["id"]))

    def transcribe_result(self):
        self._enqueue(lambda item: transcribe_result(item["output_file"]))

    def _enqueue(self, service):
        item = self._item()
        if item is None or self._busy:
            return

        def done(result):
            self._busy = False
            job_id, converting = result
            page = self.window_.navigate("convert" if converting else "queue")
            if converting and hasattr(page, "follow"):
                page.follow(job_id, converting)
            elif hasattr(page, "reveal"):
                page.reveal(job_id, "Item na fila. Use Processar fila para iniciar.")

        def failed(exc):
            self._busy = False
            self.say(str(exc), "error")
            self._checked = None
            self._select()

        if self.call(lambda *_: service(item), done, failed):
            self._busy = True
            self.again.setEnabled(False)

    def copy(self):
        item = self._item()
        if item and source(item):
            QApplication.clipboard().setText(source(item))
            self.say("Copiado.", "success")

    def open(self, key):
        item = self._item()
        if item and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(item[key]).absolute()))):
            self.say("Nenhum aplicativo abriu este arquivo.", "error")

    def ask_clear(self):
        def counted(result):
            total = result[1]

            def erase():
                self.call(lambda *_: history.clear_history_records(), erased)

            def erased(_):
                self.say("Histórico limpo.", "success")
                self.resync()

            self.ask("Limpar histórico", f"Apagar {number(total)} {'registro' if total == 1 else 'registros'}, inclusive "
                     "os que a busca não mostra?\n\nTranscrições e arquivos de mídia não são apagados.",
                     [("Limpar", erase)])

        self.call(lambda *_: read("", 1, 0), counted)


def create_page(window):
    return HistoryPage(window)
