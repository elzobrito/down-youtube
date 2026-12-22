"""Fila: adicionar, ordenar, pausar e processar. Consultas e banco sempre pela ponte."""

import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QVBoxLayout

from app import interactions, jobs, queue
from app.input_resolution import InputResolutionService
from app.job_options import cookie_reference
from core.url_resolver import canonicalize_watch_url, classify_youtube_url, is_http_url, is_youtube_url
from gui_qt import theme
from gui_qt.models import job_progress
from gui_qt.models.rows import Row, RowsModel
from gui_qt.pages.new_transcription import read_lines, resolve
from gui_qt.widgets.job_card import action, plain
from gui_qt.widgets.link_field import LinkField
from gui_qt.widgets.page import CardPage
from gui_qt.widgets.rows_view import RowsView

ACTIVE_MS, IDLE_MS = 700, 2500
NO_PAUSE = ("Só dá para pausar durante o download, se o servidor aceitar continuar depois e se o áudio "
            "não estiver sendo convertido ao mesmo tempo. Use Cancelar.")


def count(n, one="item", many="itens"):
    return f"{n} {one if n == 1 else many}"


class Resolver:
    """Um vídeo do YouTube entra sozinho, sem consulta. Listas e outros sites são consultados."""

    def __init__(self, service):
        self.service = service

    def submit(self, inputs, **options):
        url = inputs[0]
        if not is_youtube_url(url) or classify_youtube_url(url) == "playlist":
            return self.service.submit(inputs, **options)
        done = SimpleNamespace(status="done", items=[SimpleNamespace(url=canonicalize_watch_url(url), title=None)])
        return SimpleNamespace(snapshot=lambda: done, cancel=lambda: None)


def read_list(path):
    lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def moment(value):
    try:
        return datetime.fromisoformat(value).strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError):
        return ""


def describe(item, job=None, asking=False):
    """Linha da tela para um item da fila. `job` só para o que está em execução."""
    detail = ["Conversão"] if item.kind == "convert" else []
    if item.attempt > 1:
        detail.append(f"tentativa {item.attempt}")
    if item.status == "failed":
        state, level = "Falhou", "error"
        detail.append(item.error or "Motivo não informado")
    elif item.status == "running":
        state, level = "Em execução", "active"
        if item.cancelling:
            state = "Cancelando…"
        elif asking:
            state = "Aguardando sua resposta"
        elif job is not None:
            progress = job_progress.read(job.progress)
            stage = next((name for _, name, mark in progress.stages if mark == "active"), "")
            percent = f" {progress.percent}%" if progress.percent is not None else ""
            state = f"{stage}{percent}" if stage else state
            detail.append(progress.message)
            if job.executor_pid != os.getpid():
                detail.append("em outro processo")
    elif item.paused:
        state, level = "Pausado", "held"
    elif item.status == "draft":
        state, level = "Na fila", "info"
    elif item.held:
        state, level = "Fila pausada", "held"
    else:
        state, level = "Aguardando a vez", "info"
    name = item.value if item.input_type == "url" else Path(item.value).name
    text = " · ".join(part for part in detail if part)
    return Row(item.id, name, text[:1].upper() + text[1:], state, level, moment(item.created_at),
               movable=item.status in ("draft", "queued"), data=item)


def observe():
    items = queue.queue_view()
    running = jobs.list_jobs(status="running", limit=1)
    job = running[0] if running else None
    asking = bool(job and job.executor_pid == os.getpid() and interactions.list_pending_interactions(job.id))
    rows = [describe(item, job if job and item.id == job.id else None, asking) for item in items]
    return SimpleNamespace(rows=rows, job=job, pausable=jobs.can_pause_download(job),
                           outside=bool(job) and all(item.id != job.id for item in items))


def reordered(rows, picked, target):
    """IDs dos itens que trocam de lugar, na nova ordem.

    `target`: "up", "down", "top" ou a linha antes da qual soltar.
    """
    movable = [row.id for row in rows if row.movable]
    chosen = set(picked)
    order = list(movable)
    if target in ("up", "down"):
        step = -1 if target == "up" else 1
        for i in range(len(order))[::-step]:
            j = i + step
            if 0 <= j < len(order) and order[i] in chosen and order[j] not in chosen:
                order[i], order[j] = order[j], order[i]
    else:
        before = 0 if target == "top" else sum(row.movable for row in rows[:target])
        order = ([i for i in movable[:before] if i not in chosen] + [i for i in movable if i in chosen]
                 + [i for i in movable[before:] if i not in chosen])
    changed = [i for i, (new, old) in enumerate(zip(order, movable)) if new != old]
    return order[changed[0]:changed[-1] + 1] if changed else []


class QueuePage(CardPage):
    def __init__(self, window, *, resolver=None):
        super().__init__(window)
        self.resolver = Resolver(resolver or InputResolutionService())
        self._observing = self._resolving = None
        self._seen = self._reveal = None
        self._busy = False
        self._waiting = []
        self._again = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.poll)
        self._build()
        self.restyle(window.theme)
        self._select()

    # Montagem

    def _build(self):
        entry = QFrame()
        entry.setObjectName("card")
        row = QHBoxLayout(entry)
        row.setContentsMargins(16, 12, 16, 12)
        self.field = LinkField()
        self.field.setAccessibleName("Links ou arquivos para a fila")
        self.field.setToolTip("Um por linha. Enter põe na fila, Shift+Enter abre outra linha, Esc limpa.")
        self.field.submitted.connect(self.add)
        self.add_button = action("Pôr na fila", self.add, "Pôr na fila sem iniciar (Enter)")
        self.import_button = action("Importar lista", self.import_list, "Ler links de um arquivo .txt, um por linha")
        self.abort = action("Cancelar consulta", self.cancel_lookup)
        row.addWidget(self.field, 1, Qt.AlignmentFlag.AlignTop)
        for button in (self.add_button, self.import_button, self.abort):
            button.setMinimumHeight(44)
            row.addWidget(button, 0, Qt.AlignmentFlag.AlignTop)
        self.abort.hide()
        self.body.addWidget(entry)
        self.body.addWidget(self.notice)
        self.notice.hide()

        head = QHBoxLayout()
        head.setSpacing(8)
        self.summary = plain("section")
        self.process = action("Processar fila", lambda: self.run(), "Iniciar os itens na fila e os que falharam")
        self.process.setObjectName("primary")
        self.hold = action("Pausar fila", lambda: self.hold_queue(True), "O item em execução termina; os próximos esperam")
        self.release = action("Retomar fila", lambda: self.hold_queue(False))
        self.clear = action("Limpar fila", self.ask_clear)
        head.addWidget(self.summary, 1)
        for button in (self.process, self.hold, self.release, self.clear):
            head.addWidget(button)
        self.body.addLayout(head)

        self.empty = QLabel("A fila está vazia. Cole um link acima ou importe uma lista.")
        self.empty.setObjectName("muted")
        self.empty.hide()
        self.body.addWidget(self.empty)
        self.model = RowsModel(self)
        self.list = RowsView(self, "Itens da fila", many=True, movable=True)
        self.list.setModel(self.model)
        self.list.changed.connect(self._select)
        self.list.menu.connect(self._menu)
        self.list.dropped.connect(self.move)
        self.list.shortcut("Del", self.ask_remove)
        self.list.shortcut("Ctrl+C", self.copy)
        self.list.shortcut("Alt+Up", lambda: self.move("up"))
        self.list.shortcut("Alt+Down", lambda: self.move("down"))
        self.list.shortcut("Alt+Home", lambda: self.move("top"))
        self.body.addWidget(self.list, 1)

        self.tools = QHBoxLayout()
        self.tools.setSpacing(8)
        self.up = action("Subir", lambda: self.move("up"), "Subir na fila (Alt+↑)")
        self.down = action("Descer", lambda: self.move("down"), "Descer na fila (Alt+↓)")
        self.top = action("Primeiro", lambda: self.move("top"), "Executar antes dos outros (Alt+Home)")
        self.pause = action("Pausar", self.toggle_pause)
        self.cancel = action("Cancelar", self.cancel_running, "Cancelar o item em execução")
        self.copy_button = action("Copiar link", self.copy, "Copiar o link ou caminho (Ctrl+C)")
        self.remove = action("Remover", self.ask_remove, "Remover da fila (Delete)")
        for button in (self.up, self.down, self.top, self.pause, self.cancel):
            self.tools.addWidget(button)
        self.tools.addStretch()
        self.tools.addWidget(self.copy_button)
        self.tools.addWidget(self.remove)
        self.body.addLayout(self.tools)
        self.process.setEnabled(False)
        self.clear.setEnabled(False)
        self.hold.hide()
        self.release.hide()

    def restyle(self, value):
        super().restyle(value)
        self.list.delegate.dark = value == theme.DARK
        self.list.viewport().update()

    # Leitura

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous():
            self.poll()

    def hideEvent(self, event):
        super().hideEvent(event)
        if not event.spontaneous():
            self._timer.stop()

    def poll(self):
        """Uma consulta por vez; outro pedido durante a leitura repete a consulta."""
        self._timer.stop()
        if self._observing:
            self._again = True
            return
        self._observing = self.call(lambda *_: observe(), self._observed, self._poll_failed)

    def _poll_failed(self, exc):
        self._observing = None
        self.say(f"Sem leitura da fila. Tentando de novo. {exc}", "error")
        self._next(IDLE_MS)

    def _next(self, delay):
        if self._again:
            self._again = False
            self.poll()
        elif self.isVisible():
            self._timer.start(delay)

    def _observed(self, seen):
        self._observing = None
        self._seen = seen
        self.list.show_rows(seen.rows)
        row = self.model.find(self._reveal)
        if row is not None:
            self.list.select([self._reveal], self._reveal)
            self.list.scrollTo(self.model.index(row))
            self._reveal = None
        items = [row.data for row in seen.rows]
        waiting = [item for item in items if item.status == "queued"]
        ready = [item for item in items if item.status in ("draft", "failed")]
        self.process.setEnabled(bool(ready) and not self._busy)
        self.clear.setEnabled(any(row.movable for row in seen.rows))
        self.hold.setVisible(any(not item.held and not item.paused for item in waiting))
        self.release.setVisible(any(item.held for item in waiting))
        parts = [count(len(items))] if items else []
        failed = sum(item.status == "failed" for item in items)
        if failed:
            parts.append(f"{failed} com falha")
        if any(item.held for item in waiting):
            parts.append("fila pausada")
        if seen.outside:
            parts.append("outro trabalho em execução")
        self.summary.setText(" · ".join(parts))
        self.empty.setVisible(not items)
        self.list.setVisible(bool(items))
        self._select()
        self._next(ACTIVE_MS if seen.job is not None or waiting else IDLE_MS)

    def resync(self):
        self.poll()

    def reveal(self, job_id, text):
        """Mostra um item que outra tela acabou de pôr na fila."""
        self._reveal = job_id
        self.say(text, "success")
        self.poll()

    # Seleção

    def _picked(self):
        return [row.data for row in self.list.selected()]

    def _pause_choice(self, items):
        """(texto, dica, ação) do botão de pausa para a seleção; sem ação, fica desativado."""
        if len(items) == 1 and items[0].status == "running":
            ok = self._seen and self._seen.pausable and self._seen.job.id == items[0].id
            return "Pausar download", "Guardar o que já baixou e continuar depois" if ok else NO_PAUSE, \
                (lambda *_: jobs.pause_download(items[0].id)) if ok else None
        held = [item.id for item in items if item.paused]
        if held:
            return "Retomar", "Voltar a executar na ordem da fila", lambda *_: [queue.resume_item(i) for i in held]
        waiting = [item.id for item in items if item.status == "queued"]
        tip = "Deixar este item de fora até retomar" if waiting else "Só itens que aguardam a vez podem ser pausados"
        return "Pausar", tip, (lambda *_: [queue.pause_item(i) for i in waiting]) if waiting else None

    def _select(self):
        items = self._picked()
        movable = any(item.status in ("draft", "queued") for item in items) and not self._busy
        for button in (self.up, self.down, self.top):
            button.setEnabled(movable)
        text, tip, run = self._pause_choice(items)
        self.pause.setText(text)
        self.pause.setAccessibleName(text)
        self.pause.setToolTip(tip)
        self.pause.setEnabled(run is not None)
        self.cancel.setEnabled(any(item.status == "running" and not item.cancelling for item in items))
        self.copy_button.setEnabled(bool(items))
        self.remove.setEnabled(any(item.status != "running" for item in items))

    def _menu(self, menu):
        ready = [item.id for item in self._picked() if item.status in ("draft", "failed")]
        if ready:
            menu.addAction("Processar só este" if len(ready) == 1 else f"Processar só estes {len(ready)}",
                           lambda: self.run(ready))
            menu.addSeparator()
        for button in (self.pause, self.cancel, self.up, self.down, self.top, self.copy_button, self.remove):
            menu.addAction(button.text(), button.click).setEnabled(button.isEnabled())

    # Ações

    def _do(self, service, done=None):
        """Uma ação por vez. Outra pedida durante a execução espera, para nenhum clique se perder."""
        if self._busy:
            self._waiting.append((service, done))
            return

        def settled():
            self._busy = False
            if self._waiting:
                self._do(*self._waiting.pop(0))

        def finished(result):
            settled()
            if done:
                done(result)
            self.poll()

        def failed(exc):
            settled()
            if isinstance(exc, (queue.JobNotEditableError, KeyError)):
                self.say("Um dos itens mudou nesse meio-tempo. Confira a fila e tente de novo.", "error")
            else:
                self.failed(exc)
            self.poll()

        self._busy = bool(self.call(service, finished, failed))

    def run(self, ids=None):
        def started(result):
            _, promoted = result
            self.say(f"{count(len(promoted))} para processar." if promoted else "Nada para processar.",
                     "success" if promoted else "info")

        self._do(lambda *_: queue.process_queue(job_ids=ids, include_failed=True), started)

    def hold_queue(self, hold):
        text = "Fila pausada. O item em execução termina." if hold else "Fila retomada."
        self._do(lambda *_: queue.pause_queue() if hold else queue.resume_queue(), lambda _: self.say(text))

    def move(self, target):
        if self._busy or self._seen is None:
            return
        order = reordered(self.model.rows, [item.id for item in self._picked()], target)
        if order:
            self._do(lambda *_: queue.reorder_items(order))

    def toggle_pause(self):
        items = self._picked()
        text, _, run = self._pause_choice(items)
        if run is None:
            return

        def done(result):
            if text == "Pausar download":
                self.say("Pausando o download…" if result else NO_PAUSE, "info" if result else "error")
            else:
                self.say("")

        self._do(run, done)

    def cancel_running(self):
        job_id = next((item.id for item in self._picked() if item.status == "running"), None)
        if job_id:
            self._do(lambda *_: jobs.cancel_job(job_id), lambda _: self.say("Cancelando. O item sai da fila."))

    def copy(self):
        values = [item.value for item in self._picked()]
        if values:
            QApplication.clipboard().setText("\n".join(values))
            self.say("Copiado." if len(values) == 1 else f"{len(values)} copiados.", "success")

    def ask_remove(self):
        items = [item for item in self._picked() if item.status != "running"]
        ids = [item.id for item in items]

        def removed(n):
            rest = " Um item já tinha começado ou terminado." if n < len(ids) else ""
            self.say(f"{count(n)} {'removido' if n == 1 else 'removidos'}.{rest}", "error" if rest else "success")

        def remove():
            self._do(lambda *_: queue.remove_items(ids), removed)

        if len(ids) == 1:
            remove()
        elif ids:
            self.ask("Remover da fila", f"Remover {len(ids)} itens da fila?", [("Remover", remove)])

    def ask_clear(self):
        def asked(n):
            if not n:
                self.say("Não há itens para limpar.")
                return
            self.ask("Limpar fila", f"Remover {count(n)} da fila?\n\nO item em execução, os que falharam e o "
                     "Histórico não mudam.", [("Limpar", lambda: self._do(
                         lambda *_: queue.clear_queue(),
                         lambda total: self.say(f"{count(total)} {'removido' if total == 1 else 'removidos'}.", "success")))])

        self.call(lambda *_: queue.count_clearable(), asked)

    # Entrada

    def add(self):
        lines = self.field.lines()
        if lines:
            self._resolve(lambda: lines)
        else:
            self.say("Cole um link ou importe uma lista.", "error")
            self.field.setFocus()

    def import_list(self):
        dialog = QFileDialog(self, "Importar lista")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        dialog.setNameFilters(["Arquivo de texto (*.txt *.TXT)", "Todos (*)"])
        dialog.fileSelected.connect(self.import_file)
        dialog.open()

    def import_file(self, path):
        self._resolve(lambda: read_list(path), keep=self.field.lines())

    def _look(self, busy):
        for widget in (self.field, self.add_button, self.import_button):
            widget.setEnabled(not busy)
        self.abort.setVisible(busy)
        if not busy:
            self._resolving = None

    def cancel_lookup(self):
        if self._resolving:
            self._resolving.cancel()
        self._look(False)
        self.say("Consulta cancelada.")
        self.poll()

    def _resolve(self, read, keep=()):
        if self._resolving:
            return

        def work(stop, _):
            entries = read_lines(read())
            found = resolve(stop, self.resolver, entries, False, cookie_reference({}))
            if found is None or stop.is_set():
                return [], [], 0
            items, problems, _ = found
            return queue.add_items([(value, kind) for value, kind, _ in items]), problems, len(entries)

        def failed(exc):
            self._look(False)
            if isinstance(exc, UnicodeDecodeError):
                self.say("O arquivo não é um texto em UTF-8.", "error")
            else:
                self.failed(exc)

        self._look(True)
        self.say("Conferindo os links…")
        self._resolving = self.call(work, lambda result: self._added(*result, keep), failed)

    def _added(self, ids, problems, total, keep):
        """No campo fica só o que não entrou, com o motivo no aviso."""
        self._look(False)
        self.field.set_lines([*keep, *(entry.raw for entry in problems)])
        n = len(ids)
        text = f"{count(n)} {'adicionado' if n == 1 else 'adicionados'} à fila." if n or problems else \
            "A lista não tem links."
        if problems:
            names = "; ".join(f"{entry.raw[:60]} ({entry.reason})" for entry in problems[:3])
            rest = f" e mais {len(problems) - 3}" if len(problems) > 3 else ""
            text = f"{text} Não adicionado: {names}{rest}."
        self.say(text, "error" if problems or not total else "success")
        self.field.setFocus()
        self.poll()


def create_page(window):
    return QueuePage(window)
