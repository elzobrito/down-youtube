"""Configurações. Um formulário único, gravado de uma vez; banco e programas sempre pela ponte."""

import sys
from threading import Event

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout, QWidget,
)

from app import settings
from gui_qt import theme
from gui_qt.pages.diagnostics import DiagnosticsCard, ModelsCard
from gui_qt.pages.new_transcription import CLEANING, LANGUAGES, existing_folder, show_folder
from gui_qt.widgets.hero import Check
from gui_qt.widgets.job_card import action, plain
from gui_qt.widgets.page import CardPage, Either
from integrations.notifications import notify_completion

NAMES = {
    "ffmpeg_path": "FFmpeg", "whisper_cli": "Whisper", "whisper_model": "Modelo do Whisper",
    "cookies_path": "Arquivo de cookies", "whisper_vad_model": "Modelo de detecção de voz",
}


class SettingsPage(CardPage):
    def __init__(self, window):
        super().__init__(window)
        self.fields = {}
        self.problems = {}
        self._stored = None  # valores do banco na última leitura
        self._shown = {}  # os mesmos, no formato da tela
        self._saving = False
        self._task = None  # backup, restauração ou memória: um por vez
        self._halt = Event()
        self._build()
        self.restyle(window.theme)
        self._changed()

    # Montagem

    def _build(self):
        card = self._card("Transcrição")
        row = self._columns(card, 2)
        self._put(row, 0, "Idioma falado", self._list("whisper_language", "Idioma falado",
                                                      [(full, name) for _, name, full in LANGUAGES]))
        self._put(row, 1, "Limpeza de áudio", self._list(
            "asr_audio_preprocess", "Limpeza de áudio", CLEANING, "Reduz ruído antes de transcrever"))
        card.addWidget(self._flag("whisper_use_gpu", "Usar a placa de vídeo (CUDA) quando disponível"))

        card = self._card("Arquivos")
        self._path(card, "output_dir", "Pasta de saída", folder=True, hint="Downloads/Transcricoes")
        self._path(card, "cookies_path", "Arquivo de cookies (opcional)", ["Cookies (*.txt *.TXT)"])
        checks = self._columns(card, 2)
        for place, (key, text, tip) in enumerate((
            ("keep_audio", "Guardar áudio", "Manter o áudio na pasta de saída depois de transcrever"),
            ("audio_download_best_quality", "Melhor qualidade de áudio",
             "Baixa o melhor áudio do site. Com “Guardar áudio”, mantém também o arquivo original"),
            ("keep_video", "Guardar vídeo", "Manter o vídeo na pasta de saída depois de transcrever"),
            ("video_download_best_quality", "Melhor qualidade de vídeo",
             "Com “Guardar vídeo”, baixa a melhor imagem disponível, que pode vir em MKV"),
            ("use_streaming_pipeline", "Converter enquanto baixa", "Mais rápido: não espera o fim do download"),
        )):
            checks.addWidget(self._flag(key, text, tip), place // 2, place % 2)

        card = self._card("Avisos e aparência")
        row = QHBoxLayout()
        row.addWidget(self._flag("notifications_enabled", "Avisar na área de trabalho quando terminar"))
        self.test = action("Testar aviso", self.test_notification)
        row.addWidget(self.test)
        row.addStretch()
        card.addLayout(row)
        row = QHBoxLayout()
        self.look = self.choice("Tema", ((theme.LIGHT, "Claro"), (theme.DARK, "Escuro")))
        self.look.activated.connect(self._choose_theme)
        about = action("Sobre", self.window_.show_about)
        about.setObjectName("about")
        row.addWidget(self.caption("Tema", self.look))
        row.addWidget(self.look)
        row.addWidget(about)
        row.addStretch()
        card.addLayout(row)

        card = self._card("Programas e modelo")
        self._path(card, "ffmpeg_path", "FFmpeg")
        self._path(card, "whisper_cli", "Whisper (whisper-cli)")
        self._path(card, "whisper_model", "Modelo do Whisper", ["Modelo (*.bin *.BIN)"])
        self.diagnostics = DiagnosticsCard(self)
        self.body.addWidget(self.diagnostics)
        self.models = ModelsCard(self)
        self.body.addWidget(self.models)

        card = self._card("Inteligência artificial local (Ollama)")
        self._text(card, "ollama_url", "Endereço do servidor")
        row = self._columns(card, 2)
        self._text(row, "ollama_model", "Modelo do chat", 0)
        self._text(row, "transcript_improvement_model", "Modelo para aprimorar transcrições", 1)

        card = self._card("Memória")
        card.addWidget(self._flag("rag_enabled", "Guardar as transcrições na memória de busca",
                                  "Permite ao chat procurar em toda a biblioteca"))
        row = self._columns(card, 2)
        self._put(row, 0, "Como indexar", self._list("rag_embedding_provider", "Como indexar", (
            ("ollama", "Por significado (Ollama)"), ("hash", "Simples, sem IA"))))
        self._text(row, "rag_embedding_model", "Modelo de indexação", 1)
        self._text(card, "rag_sqlite_cli", "Programa rag-sqlite")
        row = QHBoxLayout()
        self.memory_buttons = [
            action("Verificar", lambda: self.memory("Verificando a memória…", lambda *_: settings.memory_health(),
                                                    self._healthy), "Conferir se a memória responde"),
            action("Sincronizar", lambda: self.memory("Sincronizando…", settings.memory_reconcile),
                   "Acrescentar o que falta na memória e retirar o que sobra"),
            action("Reindexar tudo", self.ask_reindex, "Indexar de novo todas as transcrições"),
            action("Remover órfãos", lambda: self.memory("Procurando órfãos…", settings.memory_prune),
                   "Retirar da memória o que não existe mais na biblioteca"),
        ]
        for button in self.memory_buttons:
            row.addWidget(button)
        self.stop = action("Parar", self.stop_task, "Parar depois do item atual")
        self.stop.hide()
        row.addWidget(self.stop)
        row.addStretch()
        card.addLayout(row)
        self.memory_notice = self._notice(card)

        card = self._card("Cópia de segurança")
        row = QHBoxLayout()
        self.backup = action("Fazer backup", self.choose_backup_folder, "Guardar uma cópia conferida do banco de dados")
        self.restore = action("Restaurar backup", self.choose_backup_file, "Voltar a biblioteca a uma cópia anterior")
        row.addWidget(self.backup)
        row.addWidget(self.restore)
        row.addStretch()
        card.addLayout(row)
        self.backup_notice = self._notice(card)

        card = self._card("Ajustes avançados")
        self.more = action("Mostrar ajustes avançados", self._toggle_advanced)
        self.more.setObjectName("plainButton")
        card.addWidget(self.more, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced = QWidget()
        inner = QVBoxLayout(self.advanced)
        inner.setContentsMargins(0, 0, 0, 0)
        card.addWidget(self.advanced)
        grid = self._columns(inner, 3)
        for place, (key, text) in enumerate((
            ("whisper_long_audio_threshold_seconds", "Dividir áudios acima de (min)"),
            ("whisper_chunk_seconds", "Tamanho do pedaço (min)"),
            ("whisper_chunk_overlap_seconds", "Repetição entre pedaços (s)"),
            ("whisper_threads", "Threads (0 = automático)"),
            ("whisper_beam_size", "Beam size (1 a 8)"),
            ("whisper_best_of", "Best of (1 a 8)"),
            ("whisper_max_context", "Contexto máximo (-1 = padrão)"),
        )):
            self._text(grid, key, text, place % 3, place // 3)
        inner.addWidget(self._flag("whisper_prefer_silence_chunks", "Cortar perto de silêncios"))
        inner.addWidget(self._flag("whisper_suppress_nst", "Ignorar sons que não são fala"))
        inner.addWidget(self._flag("whisper_vad_enabled", "Detectar voz antes de transcrever (VAD)"))
        self._path(inner, "whisper_vad_model", NAMES["whisper_vad_model"], ["Modelo (*.bin *.BIN)"],
                   hint="Procurado ao lado do modelo do Whisper")
        self.advanced.hide()
        self.body.addStretch()

        footer = QHBoxLayout()
        size = self.notice.sizePolicy()
        size.setRetainSizeWhenHidden(True)
        self.notice.setSizePolicy(size)
        footer.addWidget(self.notice, 1)
        self.undo = action("Descartar", self.discard, "Voltar aos valores salvos")
        self.save_button = action("Salvar", self.save, "Salvar as configurações")
        self.save_button.setObjectName("primary")
        footer.addWidget(self.undo)
        footer.addWidget(self.save_button)
        self.layout().addLayout(footer)

    def _card(self, title):
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)
        name = QLabel(title)
        name.setObjectName("section")
        layout.addWidget(name)
        self.body.addWidget(frame)
        return layout

    def _notice(self, card):
        label = plain("pageNotice", wrap=True)
        label.hide()
        card.addWidget(label)
        return label

    @staticmethod
    def _columns(card, count):
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(6)
        for column in range(count):
            grid.setColumnStretch(column, 1)
        card.addLayout(grid)
        return grid

    def _put(self, place, column, text, widget, row=0, key=None):
        """Rótulo, campo e espaço do problema, em uma coluna da grade ou na largura do cartão."""
        box = QVBoxLayout()
        box.setSpacing(4)
        box.addWidget(self.caption(text, widget if isinstance(widget, QWidget) else None))
        if isinstance(widget, QWidget):
            box.addWidget(widget)
        else:
            box.addLayout(widget)
        if key:
            problem = QLabel()
            problem.setObjectName("problem")
            problem.setWordWrap(True)
            problem.hide()
            self.problems[key] = problem
            box.addWidget(problem)
        if isinstance(place, QGridLayout):
            place.addLayout(box, row, column, Qt.AlignmentFlag.AlignTop)
        else:
            place.addLayout(box)

    def _list(self, key, name, items, tip=None):
        field = self.choice(name, items, tip)
        field.currentIndexChanged.connect(self._changed)
        self.fields[key] = field
        return field

    def _flag(self, key, text, tip=None):
        field = self.check(text, tip)
        field.toggled.connect(self._changed)
        self.fields[key] = field
        return field

    def _line(self, key, name):
        field = QLineEdit()
        field.setAccessibleName(name)
        field.setMinimumHeight(36)
        field.textChanged.connect(self._changed)
        self.fields[key] = field
        return field

    def _text(self, place, key, name, column=0, row=0):
        self._put(place, column, name, self._line(key, name), row, key)

    def _path(self, card, key, name, patterns=(), folder=False, hint=""):
        field = self._line(key, name)
        field.setPlaceholderText(hint)
        row = QHBoxLayout()
        row.addWidget(field, 1)
        row.addWidget(action("Escolher", lambda: self._browse(field, name, patterns, folder), f"Escolher {name}"))
        if folder:
            row.addWidget(action("Abrir", self.open_output_folder, "Abrir a pasta de saída"))
        self._put(card, 0, name, row, key=key)

    def open_output_folder(self):
        """A pasta escrita no campo, mesmo antes de salvar."""
        path = self.fields["output_dir"].text().strip()
        self.call(lambda *_: existing_folder(path), lambda folder: show_folder(folder, self.say),
                  lambda exc: self.say(str(exc), "error"), key="folder")

    def _browse(self, field, name, patterns, folder):
        self._dialog(f"Escolher {name}", field.setText, patterns, folder)

    def _dialog(self, title, chosen, patterns=(), folder=False):
        dialog = QFileDialog(self, title)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if folder:
            dialog.setFileMode(QFileDialog.FileMode.Directory)
            dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        else:
            dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
            dialog.setNameFilters([*patterns, "Todos (*)"])
        dialog.fileSelected.connect(chosen)
        dialog.open()

    def _toggle_advanced(self):
        self.advanced.setVisible(self.advanced.isHidden())
        text = "Mostrar ajustes avançados" if self.advanced.isHidden() else "Ocultar ajustes avançados"
        self.more.setText(text)
        self.more.setAccessibleName(text)
        self.more.setToolTip(text)

    def restyle(self, value):
        super().restyle(value)
        self.look.setCurrentIndex(self.look.findData(value))

    def _choose_theme(self):
        if self.look.currentData() != self.window_.theme:
            self.window_.toggle_theme()

    # Formulário

    def showEvent(self, event):
        super().showEvent(event)
        if not event.spontaneous() and not self._saving:
            if not self.edited():
                self.say("")
            self.call(lambda *_: settings.get_all_settings(), self._loaded, key="load")

    def values(self):
        return {key: (field.isChecked() if isinstance(field, Check) else
                      field.text() if isinstance(field, QLineEdit) else field.currentData())
                for key, field in self.fields.items()}

    def edited(self):
        return {key for key, value in self.values().items() if value != self._shown.get(key)}

    def _loaded(self, stored, replace=False):
        """Mostra o que está gravado. O que o usuário já mudou na tela é mantido."""
        if self._saving:
            return
        keep = set() if replace or self._stored is None else self.edited()
        self._stored = stored
        fresh = settings.form_values(stored)
        spoken = fresh["whisper_language"].strip().lower() or "pt"
        fresh["whisper_language"] = next((full for code, _, full in LANGUAGES if spoken in (code, full)), spoken)
        for key, field in self.fields.items():
            value = fresh[key]
            if not isinstance(field, (Check, QLineEdit)) and field.findData(value) < 0:
                field.addItem(value, value)
            if key in keep:
                continue
            if isinstance(field, Check):
                field.setChecked(value)
            elif isinstance(field, QLineEdit):
                field.setText(value)
                field.setCursorPosition(0)
            else:
                field.setCurrentIndex(field.findData(value))
        self._shown = fresh
        self._changed()
        self.diagnostics.refresh()
        self.models.refresh()

    def _changed(self, *_):
        ready = self._stored is not None and not self._saving
        dirty = ready and bool(self.edited())
        for field in self.fields.values():
            field.setEnabled(ready)
        self.save_button.setEnabled(dirty)
        self.undo.setEnabled(dirty)
        if dirty:
            self.say("Há mudanças não salvas.", "pending")
        elif self.notice.property("level") == "pending":
            self.say("")

    def discard(self):
        if self._stored is not None:
            self._mark({})
            self._loaded(self._stored, replace=True)
            self.say("")

    def _mark(self, problems):
        for key, label in self.problems.items():
            label.setText(problems.get(key, ""))
            label.setVisible(key in problems)
            field = self.fields[key]
            field.setProperty("invalid", key in problems)
            field.setAccessibleDescription(problems.get(key, ""))
            field.style().polish(field)

    def save(self):
        if self._stored is None or self._saving or not self.edited():
            return
        try:
            result = settings.validate_form(self.values())
        except settings.SettingsError as exc:
            self._mark(exc.problems)
            first = next(field for key, field in self.fields.items() if key in exc.problems)
            if self.advanced.isAncestorOf(first) and self.advanced.isHidden():
                self._toggle_advanced()
            first.setFocus()
            self.scroll.ensureWidgetVisible(first, 0, 60)
            self.say("Nada foi salvo. Corrija os campos marcados.", "error")
            return
        self._mark({})
        # Só os campos editados: outra janela do aplicativo pode ter gravado o resto.
        edited = self.edited()
        if edited & set(settings.MINUTES) and settings.old_minutes(self._stored):
            edited |= set(settings.MINUTES)  # a tela mostra o par novo: grava os dois
        changes = {key: result[key] for key in edited}
        self._saving = True
        self._changed()

        def service(*_):
            settings.save_settings(changes)
            return settings.get_all_settings(), settings.missing_files(changes)

        if self.call(service, self._saved, self._save_failed) is None:
            self._saving = False

    def _saved(self, result):
        stored, missing = result
        self._saving = False
        self._loaded(stored, replace=True)
        if missing:
            names = ", ".join(NAMES[key] for key in missing)
            self.say(f"Salvo, mas não encontrei: {names}.", "error")
        else:
            self.say("Configurações salvas. Valem para os próximos envios.", "success")

    def _save_failed(self, exc):
        self._saving = False
        self._changed()
        self.say(f"Nada foi salvo. {exc}", "error")

    # Avisos

    def test_notification(self):
        self.test.setEnabled(False)

        def done(sent):
            self.test.setEnabled(True)
            if sent:
                self.say("Aviso enviado.", "success")
            elif sent is None:
                self.say("O sistema não aceitou o aviso.", "error")
            else:
                need = "winotify (pip install winotify)" if sys.platform == "win32" else "notify-send (pacote libnotify-bin)"
                self.say(f"Para receber avisos, instale o {need}.", "error")

        def failed(exc):
            self.test.setEnabled(True)
            self.failed(exc)

        self.call(lambda *_: notify_completion("YouTube Transcriber", "Os avisos estão funcionando."), done, failed)

    # Memória e cópia de segurança

    def _run(self, text, service, done, label, stoppable=False):
        """Uma operação por vez: a restauração não pode coincidir com as outras."""
        if self._task is not None:
            return

        def finish(then):
            def end(value):
                self._task = None
                self._idle(True)
                then(value)
            return end

        self.say(text, label=label)
        self._halt = halt = Event()
        self._task = self.call(lambda stop, publish: service(Either(stop, halt), publish), finish(done), finish(lambda exc: self._task_failed(exc, label)))
        if self._task is not None:
            self._task.progress.connect(lambda step: self.say(f"{text} {step[0]} de {step[1]}", label=label))
            self._idle(False, stoppable)

    def _idle(self, idle, stoppable=False):
        for button in (*self.memory_buttons, self.backup, self.restore):
            button.setEnabled(idle)
        self.stop.setVisible(stoppable and not idle)
        self.stop.setEnabled(True)

    def _task_failed(self, exc, label):
        # Estas recusas já explicam o motivo e o que fazer.
        known = isinstance(exc, (settings.ActiveWorkError, ValueError))
        self.say(str(exc) if known else f"Não foi possível concluir. {exc}", "error", label)

    def stop_task(self):
        # Não cancela o pedido à ponte, para o resultado parcial ainda aparecer.
        self._halt.set()
        self.stop.setEnabled(False)

    def memory(self, text, service, done=None):
        if self.edited() & {"rag_enabled", "rag_embedding_provider", "rag_embedding_model", "rag_sqlite_cli", "ollama_url"}:
            self.say("Salve as mudanças da memória antes de continuar.", "error", self.memory_notice)
            return
        self._run(text, service, done or self._memory_done, self.memory_notice, stoppable=done is None)

    def _healthy(self, stats):
        self.say(f"Memória funcionando. Transcrições: {stats['documents']}. Trechos: {stats['chunks']}.",
                 "success", self.memory_notice)

    def _memory_done(self, report):
        errors, done, total = report["errors"], report["done"], report["total"]
        if errors:
            self.say(f"Falhas: {len(errors)} de {done}. {errors[0]}", "error", self.memory_notice)
        elif done < total:
            self.say(f"Parado em {done} de {total}.", label=self.memory_notice)
        else:
            self.say(f"Pronto. Itens atualizados: {done}." if done else "Nada a corrigir.", "success", self.memory_notice)

    def ask_reindex(self):
        self.ask("Reindexar tudo", "Indexar de novo todas as transcrições? Pode demorar.\n"
                 "Um backup do banco é feito antes.",
                 [("Reindexar", lambda: self.memory("Reindexando…", settings.memory_reindex))])

    def choose_backup_folder(self):
        self._dialog("Escolher a pasta do backup", self.make_backup, folder=True)

    def make_backup(self, folder):
        self._run("Fazendo backup…", lambda *_: settings.backup_database(folder), lambda path: self.say(
            f"Backup conferido e salvo em {path}", "success", self.backup_notice), self.backup_notice)

    def choose_backup_file(self):
        self._dialog("Escolher o backup", self.ask_restore, ["Backup (*.db *.DB)"])

    def ask_restore(self, path):
        self.ask("Restaurar backup", "Trocar a biblioteca, a fila, o histórico e as configurações atuais pelas do backup?\n"
                 "O banco atual é guardado antes na pasta de backups.",
                 [("Restaurar", lambda: self.run_restore(path))])

    def run_restore(self, path, damaged=False):
        def service(*_):
            try:
                copy = settings.restore_keeping_copy(path, allow_corrupt_destination=damaged)
            except settings.CorruptDatabaseError:
                if damaged:
                    raise
                return None
            return copy, settings.get_all_settings()

        self._run("Restaurando…", service, lambda result: self._restored(path, result), self.backup_notice)

    def _restored(self, path, result):
        if result is None:
            self.say("", label=self.backup_notice)
            self.ask("Banco atual danificado", "O banco atual está danificado, e não dá para saber se há trabalho ativo.\n"
                     "Guardar o arquivo danificado e restaurar assim mesmo?",
                     [("Restaurar", lambda: self.run_restore(path, damaged=True))])
            return
        copy, stored = result
        self._mark({})
        self._loaded(stored, replace=True)
        self.window_.apply_theme(stored.get("theme"))
        text = f"Backup restaurado. O banco anterior está em {copy}"
        if stored.get("rag_enabled") != "0":
            text += "\nUse “Sincronizar” para atualizar a memória."
        self.say(text, "success", self.backup_notice)


def create_page(window):
    return SettingsPage(window)
