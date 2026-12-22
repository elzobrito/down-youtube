"""Converter mídia: um arquivo ou vários. Análise, disco e banco sempre pela ponte."""

import json
import os
from dataclasses import dataclass, field, replace
from itertools import count as numbers
from mimetypes import guess_type
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QSizePolicy

from app import conversion, jobs, queue
from app.job_options import snapshot_convert_options
from gui_qt import theme
from gui_qt.models import job_progress
from gui_qt.models.rows import Row, RowsModel
from gui_qt.pages.new_transcription import MEDIA, read_lines
from gui_qt.widgets.convert_options import AUDIO, AdvancedOptions
from gui_qt.widgets.job_card import action, plain
from gui_qt.widgets.link_field import from_mime
from gui_qt.widgets.page import CardPage
from gui_qt.widgets.rows_view import RowsView

POLL_MS = 600
FORMATS = (("mp4", "MP4 (vídeo)"), ("mkv", "MKV (vídeo)"), ("webm", "WebM (vídeo)"), ("mp3", "MP3 (só o áudio)"),
           ("m4a", "M4A (só o áudio)"), ("wav", "WAV (só o áudio)"), ("flac", "FLAC (só o áudio)"),
           ("remux", "Trocar só o contêiner"))
CONTAINERS = ("mp4", "mkv", "webm", "mov")
TRACKS = {"video": "vídeo", "audio": "áudio", "subtitle": "legenda", "attachment": "anexo", "attached_pic": "capa"}


def files(n):
    return f"{n} {'arquivo' if n == 1 else 'arquivos'}"


def subtitles(n):
    return f"{n} {'legenda' if n == 1 else 'legendas'}"


@dataclass
class Plan:
    """O que a conversão vai fazer com um arquivo, antes de enviar."""
    target: str = ""
    error: str = ""
    copy: bool = True
    notes: tuple = ()
    lost: str = ""  # faixas que só saem com a confirmação
    extras: tuple = ()  # informação, sem ser aviso
    tracks: dict = field(default_factory=dict)  # faixas do original


@dataclass
class Turn:
    """Situação de um arquivo já enviado."""
    status: str
    state: str
    level: str = "info"
    detail: str = ""
    output: str = ""


@dataclass
class Item:
    id: int
    path: str
    name: str = ""
    plan: Plan | None = None
    job: str = ""
    turn: Turn | None = None

    @property
    def live(self):
        return bool(self.job) and (self.turn is None or self.turn.status in ("draft", "queued", "running"))

    @property
    def ready(self):
        return not self.job and self.plan is not None and not self.plan.error


# Serviços: fora da thread da janela


def lost_tracks(suggestion):
    kinds = [track["type"] for track in suggestion["discarded_streams"] if track["type"] in TRACKS]
    return ", ".join(f"{kinds.count(kind)} de {TRACKS[kind]}" for kind in dict.fromkeys(kinds))


def analyze(path, options):
    try:
        found = conversion.suggest_operation(
            path, target_profile=options["profile"], target_container=options["target_container"],
            audio_stream_index=options.get("audio_stream_index"),
            video_stream_index=options.get("video_stream_index"), advanced=options.get("advanced"))
    except conversion.MediaConversionError as exc:
        unreadable = str(exc).startswith("FFprobe falhou")
        return Plan(error="O arquivo está danificado ou não é áudio nem vídeo." if unreadable else str(exc))
    if not found["compatible"]:
        return Plan(error=found["reason"], tracks=found["source_tracks"])
    notes = [change["note"] for key in ("subtitle_conversions", "audio_channel_changes") for change in found[key]]
    variable = found["variable_fps"] if options.get("advanced") is not None else None  # só interessa a quem escolhe FPS
    return Plan(copy=not found["requires_reencode"], notes=(*notes, *found["playback_warnings"]),
                lost=lost_tracks(found) if found["requires_discard_confirmation"] else "",
                extras=(*(["usa a placa de vídeo"] if (found["video_encoder"] or "").endswith("_nvenc") else []),
                        *([f"salva {subtitles(len(found['subtitle_files']))} à parte"] if found["subtitle_files"] else []),
                        *([f"FPS variável na origem, média {variable:.0f}"] if variable else []),
                        *found["option_notes"]), tracks=found["source_tracks"])


def destination(path, name, options, taken):
    """Nome final previsto, sem repetir o de outro arquivo da lista."""
    def predict(value):
        return conversion.predict_output_path(
            path, output_dir=options["output_dir"], profile=options["profile"], output_name=value or None,
            target_container=options["target_container"], on_collision=options["on_collision"])

    target = predict(name)
    if options["on_collision"] == "fail":
        if target in taken or os.path.lexists(target):
            raise ValueError(f"Já existe um arquivo com o nome {target.name}.")
        return target
    if target in taken:
        base = name or Path(path).stem
        if base.lower().endswith(target.suffix):
            base = base[:-len(target.suffix)]
        for n in numbers(1):
            wanted = f"{base} ({n}){target.suffix}"
            target = predict(wanted)
            if target.name == wanted and target not in taken:
                break
    return target


def study(stop, publish, entries, options, reencode, taken, cache):
    """Um plano por arquivo, na ordem da lista. `cache` evita analisar de novo a cada letra do nome."""
    taken = set(taken)
    for number, path, name in entries:
        if stop.is_set():
            return
        try:
            stat = os.stat(path)
            shape = {name: value for name, value in options.items() if name not in ("output_dir", "on_collision")}
            key = path, stat.st_mtime_ns, stat.st_size, json.dumps(shape, sort_keys=True)
            if key not in cache:
                cache[key] = analyze(path, options)
            found = cache[key]
            plan = replace(found)
            if not plan.error and not plan.copy and not reencode:
                what = "As opções escolhidas exigem" if options.get("advanced") else "Este formato exige"
                plan.error = f"{what} recodificar. Marque “Recodificar quando for preciso” ou escolha outro."
            if not plan.error:
                target = destination(path, name, options, taken)
                taken.add(target)
                plan.target = str(target)
        except FileNotFoundError:
            plan = Plan(error="O arquivo não está mais na pasta.")
        except (OSError, ValueError) as exc:
            plan = Plan(error=str(exc))
        publish((number, plan))


def to_the_end(job_id):
    """O lote nasce no começo da fila; a conversão espera a vez como os outros itens."""
    waiting = queue.list_items(statuses=("draft", "queued"), limit=100000, include_standalone_queued=True)
    others = [job.position for job in waiting if job.id != job_id and job.position is not None]
    if others:
        try:
            queue.reorder_item(job_id, max(others))
        except queue.JobNotEditableError:
            pass  # já começou


def send(entries, options):
    """Um lote com um trabalho por arquivo. Devolve ({item: trabalho}, {item: erro})."""
    sent, errors, batch = {}, {}, None
    for item in entries:
        plan = item.plan
        chosen = {**options, "output_name": Path(plan.target).name, "allow_reencode": not plan.copy,
                  "confirm_discard_streams": bool(plan.lost)}
        try:
            if not Path(item.path).is_file():
                raise ValueError("O arquivo não está mais na pasta.")
            if batch is None:
                made = conversion.enqueue_conversion_batch(
                    [item.path], options=chosen, title=f"Conversão ({files(len(entries))})", auto_start=False)
                batch, sent[item.id] = made["batch_id"], made["job_ids"][0]
                to_the_end(sent[item.id])
            else:
                sent[item.id] = conversion.enqueue_conversion(
                    item.path, options=chosen, batch_id=batch, auto_start=False)
        except Exception as exc:  # cada arquivo mostra o próprio motivo e os outros seguem
            errors[item.id] = str(exc)
    if sent:
        jobs.start_worker_loop()
    return sent, errors


def turn(job_id, running, batches):
    job = jobs.get_job(job_id)
    if job is None or job.status == "cancelled":
        return Turn("cancelled", "Cancelada")
    if job.status == "done":
        result = next((r for r in job.results or [] if r.get("output_file")), {})
        output, details = str(result.get("output_file") or ""), result.get("details") or {}
        saved = len(details.get("subtitle_files") or [])
        parts = [f"Criou {Path(output).name}" + (f" e {subtitles(saved)}" if saved else "")
                 + f" em {Path(output).parent}"] if output else []
        if details.get("hardware_failure"):
            parts.append("a placa de vídeo recusou este arquivo, e o processador converteu")
        return Turn("done", "Convertida", "success", " · ".join(parts), output)
    if job.status == "failed":
        return Turn("failed", "Falhou", "error", job.error_message or "Motivo não informado")
    if job.status == "running":
        percent = job_progress.read(job.progress).percent
        state = "Cancelando…" if job.cancel_requested_at else \
            "Convertendo" + (f" {percent}%" if percent is not None else "…")
        return Turn("running", state, "active")
    if job.batch_id and job.batch_id not in batches:
        batches[job.batch_id] = queue.get_batch(job.batch_id)
    batch = batches.get(job.batch_id)
    if job.status == "draft" or job.paused_at is not None or batch is not None and batch.state == "paused":
        return Turn(job.status, "Pausada", "held", "Retome pela tela Fila")
    ahead = Path(running.input_value).name if running and running.input_type == "local" else \
        running.input_value if running else ""
    return Turn("queued", "Aguardando a vez", detail=f"Em execução agora: {ahead}" if ahead else "")


def observe(job_ids):
    running = next(iter(jobs.list_jobs(status="running", limit=1)), None)
    batches = {}
    return {job_id: turn(job_id, running, batches) for job_id in job_ids}


def transcribe(paths):
    for path in paths:
        if not Path(path).is_file():
            raise ValueError(f"O arquivo não está mais na pasta: {path}")
    return queue.add_items([(path, "local") for path in paths])


# Tela


def describe(item):
    title = Path(item.path).name
    if item.job:
        now = item.turn or Turn("queued", "Aguardando a vez")
        detail = now.detail
        if not detail and item.plan:
            detail = f"Vai criar {Path(item.plan.target).name}"
        return Row(item.id, title, detail, now.state, now.level, data=item)
    plan = item.plan
    if plan is None:
        return Row(item.id, title, "", "Analisando…", data=item)
    if plan.error:
        return Row(item.id, title, plan.error, "Não converte", "error", data=item)
    parts = [f"Vai criar {Path(plan.target).name}",
             "sem recodificar" if plan.copy else "recodifica, demora mais",
             *plan.extras, *([f"perde faixas: {plan.lost}"] if plan.lost else []), *plan.notes]
    warned = bool(plan.lost or plan.notes)
    return Row(item.id, title, " · ".join(parts), "Pronto, com aviso" if warned else "Pronto",
               "held" if warned else "success", data=item)


class ConvertPage(CardPage):
    def __init__(self, window):
        super().__init__(window)
        self.items = []
        self._number = numbers(1)
        self._cache = {}
        self._folder = ""
        self._own_folder = False  # escolhida aqui; senão, a das Configurações
        self._studying = self._observing = None
        self._sending = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.poll)
        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.setInterval(200)
        self._typing.timeout.connect(self.study)
        self.setAcceptDrops(True)
        self._build()
        self.restyle(window.theme)
        self._show()

    # Montagem

    def _build(self):
        card = QFrame()
        card.setObjectName("card")
        card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        grid = QGridLayout(card)
        grid.setContentsMargins(20, 14, 20, 14)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        self.format = self.choice("Converter para", FORMATS)
        self.container = self.choice("Contêiner", [(c, c.upper()) for c in CONTAINERS],
                                     "Mantém o vídeo e o áudio como estão e troca só o tipo do arquivo")
        self.collision = self.choice("Se o nome já existir", [("rename", "Criar com outro nome"),
                                                              ("fail", "Não converter")],
                                     "Nenhum arquivo existente é substituído")
        self.folder = QLineEdit()
        self.folder.setReadOnly(True)
        self.folder.setAccessibleName("Pasta de destino")
        self.folder.setMinimumHeight(36)
        self.browse = action("Escolher…", self.choose_folder, "Escolher a pasta de destino")
        self.browse.setMinimumHeight(36)
        self.reencode = self.check("Recodificar quando for preciso",
                                   "Demora mais e pode perder um pouco de qualidade. Sem isto, só entram os "
                                   "arquivos que o formato aceita como estão")
        self.reencode.setChecked(True)
        self.container_caption = self.caption("Contêiner", self.container)
        for column, (caption, widget) in enumerate((
                (self.caption("Converter para", self.format), self.format),
                (self.container_caption, self.container),
                (self.caption("Se o nome já existir", self.collision), self.collision))):
            grid.addWidget(caption, 0, column)
            grid.addWidget(widget, 1, column)
        grid.setColumnStretch(3, 1)
        place = QHBoxLayout()
        place.setSpacing(12)
        place.addWidget(self.caption("Pasta de destino", self.folder))
        place.addWidget(self.folder, 1)
        place.addWidget(self.browse)
        grid.addLayout(place, 2, 0, 1, 4)
        self.more = self.check("Opções avançadas", "Codec, resolução, qualidade, aceleração, faixas, volume e legendas")
        ticks = QHBoxLayout()
        ticks.setSpacing(24)
        ticks.addWidget(self.reencode)
        ticks.addWidget(self.more)
        ticks.addStretch()
        grid.addLayout(ticks, 3, 0, 1, 4)
        self.advanced = AdvancedOptions(self)
        self.advanced.hide()
        grid.addWidget(self.advanced, 4, 0, 1, 4)
        self.body.addWidget(card)
        self.body.addWidget(self.notice)
        self.notice.hide()

        head = QHBoxLayout()
        head.setSpacing(8)
        self.summary = plain("section")
        self.add = action("Adicionar arquivos…", self.choose_files)
        self.clear = action("Limpar lista", self.clear_list, "Tirar da lista o que não está em andamento")
        self.start = action("Converter", self.convert)
        self.start.setObjectName("primary")
        head.addWidget(self.summary, 1)
        for button in (self.clear, self.add, self.start):
            head.addWidget(button)
        self.body.addLayout(head)
        self.empty = QLabel("Arraste arquivos de áudio ou vídeo para cá, ou use Adicionar arquivos.")
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.body.addWidget(self.empty, 1)
        self.model = RowsModel(self)
        self.list = RowsView(self, "Arquivos para converter", many=True)
        self.list.setModel(self.model)
        self.list.changed.connect(self._select)
        self.list.menu.connect(self._menu)
        self.list.shortcut("Del", self.remove_selected)
        self.body.addWidget(self.list, 1)
        self.about = plain("muted", wrap=True)
        self.body.addWidget(self.about)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        self.name = QLineEdit()
        self.name.setAcceptDrops(False)
        self.name.setAccessibleName("Nome do arquivo novo")
        self.name.setToolTip("Nome do arquivo novo, sem a pasta. Vazio, usa o nome do original")
        self.name.setMinimumHeight(34)
        self.name.setMaximumWidth(320)
        self.name.textEdited.connect(self._rename)
        self.name_caption = self.caption("Nome novo", self.name)
        self.cancel = action("Cancelar", self.cancel_selected, "Cancelar a conversão selecionada")
        self.again = action("Preparar de novo", self.prepare_again, "Voltar à lista com as opções atuais")
        self.result = action("Transcrever resultado", self.transcribe_result, "Pôr o arquivo convertido na fila")
        self.show_folder = action("Abrir pasta", self.open_folder, "Abrir a pasta do arquivo convertido")
        self.remove = action("Remover", self.remove_selected, "Tirar da lista (Delete). Nenhum arquivo é apagado")
        tools.addWidget(self.name_caption)
        tools.addWidget(self.name, 1)
        tools.addStretch()
        for button in (self.cancel, self.again, self.result, self.show_folder, self.remove):
            tools.addWidget(button)
        self.body.addLayout(tools)
        self.format.currentIndexChanged.connect(self._changed)
        self.container.currentIndexChanged.connect(self._changed)
        self.collision.currentIndexChanged.connect(self._changed)
        self.reencode.toggled.connect(self._changed)
        self.advanced.changed.connect(self._changed)
        self.more.toggled.connect(self._show_advanced)
        self._fit_format()

    def restyle(self, value):
        super().restyle(value)
        self.list.delegate.dark = value == theme.DARK
        self.list.viewport().update()

    def _fit_format(self):
        remux = self.format.currentData() == "remux"
        self.container.setVisible(remux)
        self.container_caption.setVisible(remux)
        self.reencode.setVisible(not remux)
        self.advanced.set_format(self.format.currentData())

    def _show_advanced(self, on):
        self.advanced.setVisible(on)
        if on and self.advanced.hardware is None:
            self.call(lambda *_: conversion.hardware_encoders(), self.advanced.set_hardware,
                      lambda _: self.advanced.set_hardware([]), key="hardware")
        self._changed()

    # Entrada

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous():
            self.poll()
            if not self._own_folder:
                self._folder = ""
            self.study()

    def hideEvent(self, event):
        super().hideEvent(event)
        if not event.spontaneous():
            self._timer.stop()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event):
        event.acceptProposedAction()
        self.add_files(from_mime(event.mimeData()))

    def choose_files(self):
        dialog = QFileDialog(self, "Escolher áudio ou vídeo")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        patterns = " ".join(f"*.{ext} *.{ext.upper()}" for ext in sorted(MEDIA))
        dialog.setNameFilters([f"Áudio e vídeo ({patterns})", "Todos (*)"])
        dialog.filesSelected.connect(self.add_files)
        dialog.open()

    def choose_folder(self):
        dialog = QFileDialog(self, "Pasta de destino", self._folder)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        dialog.fileSelected.connect(self.set_folder)
        dialog.open()

    def set_folder(self, path):
        self._own_folder = True
        self._show_folder(path)

    def _show_folder(self, path):
        self._folder = path
        self.folder.setText(path)
        self.folder.setToolTip(path)
        self.folder.setCursorPosition(0)
        self.study()

    def add_files(self, paths):
        def classified(entries):
            here = {item.path for item in self.items if not item.job}
            refused, added = [], []
            for entry in entries:
                if entry.kind == "local":
                    if entry.value not in here:
                        here.add(entry.value)
                        added.append(Item(next(self._number), entry.value))
                else:
                    refused.append(f"{Path(entry.raw).name or entry.raw} ("
                                   f"{entry.reason or 'é um link; escolha um arquivo do computador'})")
            if added and not self.items and self.format.currentData() not in AUDIO and all(
                    (guess_type(item.path)[0] or "").startswith("audio/") for item in added):
                self.format.setCurrentIndex(self.format.findData("mp3"))  # áudio não vira vídeo
            self.items += added
            rest = f" e mais {len(refused) - 3}" if len(refused) > 3 else ""
            self.say(f"Não adicionado: {'; '.join(refused[:3])}{rest}." if refused else "", "error")
            self._show()
            if added:
                self.list.select([added[-1].id], added[-1].id)
            self.study()

        paths = [str(path) for path in paths]
        if paths:
            self.call(lambda *_: read_lines(paths), classified)

    def follow(self, job_id, path):
        """Acompanha uma conversão enviada por outra tela."""
        self.items.append(Item(next(self._number), path, job=job_id))
        self._show()
        self.list.select([self.items[-1].id], self.items[-1].id)
        self.say("Conversão na fila.", "success")
        self.poll()

    # Análise

    def options(self):
        profile = self.format.currentData()
        return {"profile": profile, "target_container": self.container.currentData() if profile == "remux" else None,
                "output_dir": self._folder, "on_collision": self.collision.currentData(),
                **(self.advanced.value() if self.more.isChecked() else {})}

    def _changed(self, *_):
        self._fit_format()
        for item in self.items:
            if not item.job:
                item.plan = None
        self.study()

    def _rename(self, text):
        item = self._one()
        if item and not item.job:
            item.name = text.strip()
            self._typing.start()
            self._show()

    def study(self):
        self._typing.stop()
        if self._studying:
            self._studying.cancel()
        self._studying = None
        if not self._folder:
            self._studying = self.call(lambda *_: snapshot_convert_options({"profile": "mp4"})["output_dir"],
                                       self._folder_found, self._study_failed)
            self._show()
            return
        entries = [(item.id, item.path, item.name) for item in self.items if not item.job]
        taken = [Path(item.plan.target) for item in self.items if item.live and item.plan]
        options, reencode, cache = self.options(), self.reencode.isChecked(), self._cache
        if entries:
            self._studying = self.call(
                lambda stop, publish: study(stop, publish, entries, options, reencode, taken, cache),
                self._studied, self._study_failed)
            if self._studying:
                self._studying.progress.connect(self._planned)
        self._show()

    def _folder_found(self, path):
        self._studying = None
        self._show_folder(path)

    def _planned(self, found):
        number, plan = found
        for item in self.items:
            if item.id == number and not item.job:
                item.plan = plan
        self._show()

    def _studied(self, _):
        self._studying = None
        waiting = [item.plan.tracks for item in self.items if not item.job and item.plan]
        self.advanced.set_tracks({kind: max((tracks.get(kind, []) for tracks in waiting), key=len, default=[])
                                  for kind in ("video", "audio")})
        self._show()

    def _study_failed(self, exc):
        self._studying = None
        self.failed(exc)
        self._show()

    # Exibição e seleção

    def _show(self):
        self.list.show_rows([describe(item) for item in self.items])
        ready = sum(item.ready for item in self.items)
        done = sum(bool(item.turn and item.turn.status == "done") for item in self.items)
        live = sum(item.live for item in self.items)
        parts = [files(len(self.items))] if self.items else []
        parts += [f"{n} {one if n == 1 else many}" for n, one, many in (
            (ready, "pronto", "prontos"), (live, "em andamento", "em andamento"),
            (done, "convertido", "convertidos")) if n]
        self.summary.setText(" · ".join(parts))
        text = "Converter" if ready < 2 else f"Converter {ready} arquivos"
        self.start.setText(text)
        self.start.setAccessibleName(text)
        self.start.setToolTip(text)
        settled = not self._studying and not self._typing.isActive() and not self._sending
        self.start.setEnabled(bool(ready) and settled)
        self.clear.setEnabled(any(not item.live for item in self.items))
        self.empty.setVisible(not self.items)
        self.list.setVisible(bool(self.items))
        self._select()

    def _picked(self):
        return [row.data for row in self.list.selected()]

    def _one(self):
        items = self._picked()
        return items[0] if len(items) == 1 else None

    def _outputs(self):
        return [item.turn.output for item in self._picked() if item.turn and item.turn.output]

    def _select(self):
        items, one = self._picked(), self._one()
        naming = one is not None and not one.job
        for widget in (self.name, self.name_caption):
            widget.setVisible(naming)
        if naming:
            self.name.setPlaceholderText(Path(one.path).stem)
            if self.name.text().strip() != one.name:
                self.name.setText(one.name)
        row = describe(one) if one else None
        self.about.setText(row.detail if row else "")
        self.about.setVisible(bool(row and row.detail))
        ended = [item for item in items if item.job and not item.live and item.turn.status != "done"]
        self.cancel.setVisible(any(item.live for item in items))
        self.again.setVisible(bool(ended))
        self.result.setVisible(bool(self._outputs()))
        self.show_folder.setVisible(bool(self._outputs()))
        self.remove.setEnabled(any(not item.live for item in items) and not self._sending)
        self.remove.setVisible(bool(self.items))

    def _menu(self, menu):
        for button in (self.cancel, self.again, self.result, self.show_folder, self.remove):
            if not button.isHidden():
                menu.addAction(button.text(), button.click).setEnabled(button.isEnabled())

    # Ações

    def _keep(self, keep):
        self.items = [item for item in self.items if keep(item)]
        self.say("")
        self._show()
        self.study()  # um nome pode ter ficado livre

    def remove_selected(self):
        chosen = {item.id for item in self._picked() if not item.live}
        if chosen and not self._sending:
            self._keep(lambda item: item.id not in chosen)

    def clear_list(self):
        if not self._sending:
            self._keep(lambda item: item.live)

    def convert(self):
        ready = [item for item in self.items if item.ready]
        if not ready or self._studying or self._sending:
            return
        losing = [item for item in ready if item.plan.lost]
        if not losing:
            self._send(ready)
            return
        listed = "\n".join(f"{Path(item.path).name}: {item.plan.lost}" for item in losing[:8])
        if len(losing) > 8:
            listed += f"\ne mais {files(len(losing) - 8)}"
        safe = [item for item in ready if not item.plan.lost]
        choices = [("Converter assim mesmo", lambda: self._send(ready))]
        if safe:
            choices.append((f"Só os outros {len(safe)}" if len(safe) > 1 else "Só o outro", lambda: self._send(safe)))
        self.ask("Faixas que ficam de fora",
                 f"O formato escolhido não leva todas as faixas destes arquivos:\n\n{listed}\n\n"
                 "Os originais não mudam.", choices)

    def _send(self, ready):
        here = {item.id for item in self.items}
        ready = [item for item in ready if item.id in here and item.ready]
        options = self.options()
        if not ready or self._sending or self._studying:
            return

        def sent(result):
            self._sending = False
            started, errors = result
            for item in self.items:
                if item.id in started:
                    item.job, item.turn = started[item.id], None
                elif item.id in errors:
                    item.plan = Plan(error=errors[item.id])
            if errors:
                self.say(f"{files(len(errors))} não {'entrou' if len(errors) == 1 else 'entraram'} na fila. "
                         "O motivo está em cada linha.", "error")
            else:
                self.say(f"{files(len(started))} na fila de conversão.", "success")
            self._show()
            self.poll()

        def failed(exc):
            self._sending = False
            self.failed(exc)
            self._show()

        self._sending = bool(self.call(lambda *_: send(ready, options), sent, failed))
        self._show()

    def cancel_selected(self):
        ids = [item.job for item in self._picked() if item.live]
        if ids:
            self.call(lambda *_: [jobs.cancel_job(job_id) for job_id in ids], lambda _: self.poll())

    def prepare_again(self):
        chosen = [item for item in self._picked() if item.job and not item.live and item.turn.status != "done"]
        failed = [item.job for item in chosen if item.turn.status == "failed"]

        def cleared(_):
            for item in chosen:
                item.job, item.turn, item.plan = "", None, None
            self.say("")
            self.study()

        # A falha sai da Fila para o arquivo não ser convertido duas vezes; o Histórico a mantém.
        self.call(lambda *_: queue.remove_items(failed) if failed else None, cleared)

    def transcribe_result(self):
        outputs = self._outputs()

        def queued(ids):
            page = self.window_.navigate("queue")
            if hasattr(page, "reveal"):
                page.reveal(ids[-1], "Item na fila. Use Processar fila para iniciar." if len(ids) == 1 else
                            f"{len(ids)} itens na fila. Use Processar fila para iniciar.")

        if outputs:
            self.call(lambda *_: transcribe(outputs), queued, lambda exc: self.say(str(exc), "error"))

    def open_folder(self):
        outputs = self._outputs()
        if outputs and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(outputs[0]).parent))):
            self.say("Nenhum aplicativo abriu a pasta.", "error")

    # Acompanhamento

    def poll(self):
        self._timer.stop()
        # Uma falha pode ser processada de novo pela Fila: vale conferir até concluir.
        followed = [item.job for item in self.items
                    if item.job and (item.turn is None or item.turn.status != "done")]
        if followed and not self._observing:
            self._observing = self.call(lambda *_: observe(followed), self._observed, self._poll_failed)

    def _observed(self, turns):
        self._observing = None
        before = any(item.live for item in self.items)
        for item in self.items:
            if item.job in turns:
                item.turn = turns[item.job]
        self._show()
        live = any(item.live for item in self.items)
        if before and not live:
            self.say("")  # o resumo e as linhas já dizem como terminou
        if live and self.isVisible():
            self._timer.start(POLL_MS)

    def _poll_failed(self, exc):
        self._observing = None
        self.say(f"Sem leitura do andamento. Tentando de novo. {exc}", "error")
        if self.isVisible():
            self._timer.start(4 * POLL_MS)


def create_page(window):
    return ConvertPage(window)
