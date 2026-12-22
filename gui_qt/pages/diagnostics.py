"""Cartões das Configurações: diagnóstico dos programas, atualização do yt-dlp e modelos do Whisper."""

from datetime import datetime
from threading import Event

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout

from app import components, devices, diagnostics, models_manager
from gui_qt.widgets.job_card import action, plain
from gui_qt.widgets.page import Either

STATES = {diagnostics.OK: ("Funciona", "success"), diagnostics.MISSING: ("Não encontrado", "error"),
          diagnostics.PROBLEM: ("Com problema", "error")}


class _Card(QFrame):
    """Um pedido por vez, com aviso próprio e, nos demorados, o botão Parar."""

    def __init__(self, page, title, key):
        super().__init__()
        self.setObjectName("card")
        self.page, self.key = page, key
        self.buttons = []
        self._halt = Event()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)
        name = QLabel(title)
        name.setObjectName("section")
        layout.addWidget(name)
        self.stop = action("Parar", self._stop, "Parar o download; nada é alterado")
        self.stop.hide()
        self.notice = plain("pageNotice", wrap=True)
        self.notice.hide()

    def _stop(self):
        # Não cancela o pedido à ponte, para o resultado ainda aparecer.
        self._halt.set()
        self.stop.setEnabled(False)

    def _busy(self, busy, stoppable=False):
        for button in self.buttons:
            button.setEnabled(not busy)
        self.stop.setVisible(busy and stoppable)
        self.stop.setEnabled(True)

    def _run(self, text, service, done, stoppable=False):
        """Usa o que está na tela, mesmo antes de salvar."""
        values = self.page.values()
        self._halt = halt = Event()
        self._busy(True, stoppable)
        self.page.say(text, label=self.notice)

        def finish(value):
            self._busy(False)
            done(value)

        def failed(exc):
            self._busy(False)
            stopped = isinstance(exc, components.Stopped)
            self.page.say(str(exc), "info" if stopped else "error", self.notice)

        request = self.page.call(lambda stop, publish: service(values, Either(stop, halt), publish), finish, failed,
                                 key=self.key)
        if request is not None and stoppable:
            request.progress.connect(lambda step: self.page.say(step, label=self.notice))
        return request


class DiagnosticsCard(_Card):
    def __init__(self, page):
        super().__init__(page, "Diagnóstico", "diagnostics")
        self.rows = []
        self.release = None
        layout = self.layout()
        self.device = plain("muted", wrap=True)
        layout.addWidget(self.device)
        self.test_programs = action("Testar programas", self.check, "Conferir se cada programa existe e responde")
        self.test_device = action("Testar dispositivo", self.confirm,
                                  "Fazer uma transcrição curta para ver se a placa de vídeo é usada")
        self.search = action("Procurar yt-dlp novo", self.look_up, "Perguntar ao site do yt-dlp qual é a versão mais nova")
        self.update_button = action("Atualizar yt-dlp", self.update_ytdlp, "Baixar, testar e passar a usar a versão nova")
        self.restore = action("Voltar à versão anterior", self.restore_ytdlp, "Voltar ao yt-dlp usado antes da atualização")
        self.buttons = [self.test_programs, self.test_device, self.search, self.update_button, self.restore]
        self.update_button.hide()
        self.restore.hide()
        for line in ((self.test_programs, self.test_device), (self.search, self.update_button, self.restore, self.stop)):
            row = QHBoxLayout()
            for button in line:
                row.addWidget(button)
            row.addStretch()
            layout.addLayout(row)
        layout.addWidget(self.notice)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(16)
        self.grid.setVerticalSpacing(8)
        self.grid.setColumnStretch(2, 1)
        layout.addLayout(self.grid)

    def refresh(self):
        self.page.call(lambda *_: diagnostics.last_run(), self._ran, key="last-run")
        self.page.call(lambda *_: components.ytdlp_dir() is not None, self.restore.setVisible, key="ytdlp")

    def _ran(self, run):
        choice = "placa de vídeo, se houver" if self.page.values()["whisper_use_gpu"] else "só o processador"
        used = "nenhuma transcrição concluída ainda"
        if run:
            used = devices.device_name(run["backend"])
            used += f", em {run['finished_at']:%d/%m/%Y %H:%M}" if run["finished_at"] else ""
            used += f" (placa não usada: {run['reason']})" if run["reason"] else ""
        self.device.setText(f"Preferência: {choice}.\nUsado na última transcrição: {used}.")

    # Programas

    def check(self):
        while self.grid.count():
            self.grid.takeAt(0).widget().deleteLater()
        self.rows = []
        request = self._run("Testando os programas…", diagnostics.check, self._checked)
        if request is not None:
            request.progress.connect(self._add)

    def _add(self, found):
        line = len(self.rows)
        self.rows.append(found)
        name = QLabel(found.name)
        text, level = STATES[found.state]
        if found.optional and found.state == diagnostics.MISSING:
            text, level = "Ausente (opcional)", "info"
        state = QLabel()
        state.setObjectName("pageNotice")
        self.page.say(text, level, state)
        parts = [found.version, found.detail, f"Serve para: {found.needed.lower()}" if found.needed else ""]
        about = plain("muted", wrap=True)
        way = components.how_to_update(found.name)
        lines = (" · ".join(p.rstrip(".") for p in parts if p), found.path, f"Para atualizar: {way}" if way else "")
        about.setText("\n".join(line for line in lines if line))
        about.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for column, widget in enumerate((name, state, about)):
            self.grid.addWidget(widget, line, column, Qt.AlignmentFlag.AlignTop if column < 2 else Qt.AlignmentFlag(0))

    def _checked(self, found):
        bad = [c.name for c in found if c.state != diagnostics.OK and not c.optional]
        moment = f"{datetime.now():%H:%M}"
        if bad:
            self.page.say(f"Precisa de atenção: {', '.join(bad)}. Testado às {moment}.", "error", self.notice)
        else:
            self.page.say(f"Tudo o que é necessário funciona. Testado às {moment}.", "success", self.notice)

    # Dispositivo

    def confirm(self):
        self._run("Fazendo uma transcrição curta…", lambda values, stop, _: devices.confirm(values, stop), self._confirmed)

    def _confirmed(self, result):
        used, wanted = devices.device_name(result["backend"]), self.page.values()["whisper_use_gpu"]
        text = f"Dispositivo usado no teste: {used}."
        if result["reason"]:
            text += f" A placa não foi usada: {result['reason']}."
        known = result["backend"] == "CPU" if not wanted else result["backend"].startswith("CUDA")
        self.page.say(text, "success" if known else "error", self.notice)

    # yt-dlp: procurar não instala; instalar é outro clique

    def look_up(self):
        self.update_button.hide()
        self._run("Procurando…", lambda values, stop, _: components.look_up(stop), self._looked, stoppable=True)

    def _looked(self, release):
        self.release = release
        self.update_button.setVisible(release["newer"])
        current = release["current"] or "nenhuma"
        if release["newer"]:
            text = (f"yt-dlp {release['version']} disponível ({components.size_text(release['size'])}). "
                    f"Em uso: {current}. Nada foi baixado ainda.")
        else:
            text = f"O yt-dlp já está na versão mais nova: {current}."
        self.page.say(text, "info" if release["newer"] else "success", self.notice)

    def update_ytdlp(self):
        release = self.release
        self._run("Baixando…", lambda values, stop, publish: components.update_ytdlp(release, stop, publish),
                  self._updated, stoppable=True)

    def _updated(self, version):
        self.update_button.hide()
        self.page.say(f"yt-dlp {version} em uso. Vale para os próximos downloads.", "success", self.notice)
        self.refresh()

    def restore_ytdlp(self):
        self.update_button.hide()
        self._run("Voltando…", lambda *_: components.restore_ytdlp(), self._updated)


class ModelsCard(_Card):
    def __init__(self, page):
        super().__init__(page, "Modelos do Whisper", "models")
        layout = self.layout()
        self.about = plain("muted", wrap=True)
        layout.addWidget(self.about)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(16)
        self.grid.setVerticalSpacing(8)
        self.grid.setColumnStretch(1, 1)
        layout.addLayout(self.grid)
        row = QHBoxLayout()
        self.offers = page.choice("Modelo para baixar", [
            (offer.file, f"{offer.label} · {components.size_text(offer.size)}") for offer in models_manager.CATALOG])
        self.get = action("Baixar modelo", self.download, "Baixar o modelo escolhido na lista e testá-lo")
        row.addWidget(self.offers)
        row.addWidget(self.get)
        row.addWidget(self.stop)
        row.addStretch()
        layout.addLayout(row)
        layout.addWidget(self.notice)
        self.rows = []
        self._working = False

    def _busy(self, busy, stoppable=False):
        self._working = busy
        self.buttons = [self.offers, self.get, *(button for _, buttons in self.rows for button in buttons)]
        super()._busy(busy, stoppable)

    def refresh(self):
        values = self.page.values()
        self.page.call(lambda *_: (models_manager.installed(values), models_manager.free_space()), self._show,
                       key="models-list")

    def _show(self, found):
        models, free = found
        self.about.setText("Os maiores acertam mais e demoram mais. Os compactos ocupam menos espaço e memória.\n"
                           f"Espaço livre: {components.size_text(free)}.")
        while self.grid.count():
            self.grid.takeAt(0).widget().deleteLater()
        self.rows = []
        chosen = self.page.values()["whisper_model"].strip()
        for line, model in enumerate(models):
            place = "" if model.ours else "fora da pasta do aplicativo"
            state = "arquivo danificado ou incompleto" if not model.whole else model.used
            text = plain("muted", wrap=True)
            text.setText("\n".join((" · ".join(part for part in (components.size_text(model.size), state, place) if part),
                                    model.path)))
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            buttons = []
            if model.whole and model.path != chosen:
                buttons.append(action("Usar", lambda path=model.path: self.use(path), f"Usar o modelo {model.label}"))
            if model.ours and not model.used:
                buttons.append(action("Remover", lambda model=model: self.ask_remove(model),
                                      f"Remover o modelo {model.label}"))
            self.rows.append((model, buttons))
            self.grid.addWidget(QLabel(model.label), line, 0, Qt.AlignmentFlag.AlignTop)
            self.grid.addWidget(text, line, 1)
            for column, button in enumerate(buttons, 2):
                button.setEnabled(not self._working)
                self.grid.addWidget(button, line, column, Qt.AlignmentFlag.AlignTop)

    def use(self, path):
        self.page.fields["whisper_model"].setText(path)
        self.page.say("Modelo escolhido. Clique em Salvar para usar nos próximos envios.", label=self.notice)
        self.refresh()

    def download(self):
        file = self.offers.currentData()
        self._run("Baixando…", lambda values, stop, publish: models_manager.download(file, values, stop, publish),
                  self._downloaded, stoppable=True)

    def _downloaded(self, path):
        self.page.say("Modelo baixado, conferido e testado. Clique em Usar para escolhê-lo.", "success", self.notice)
        self.refresh()

    def ask_remove(self, model):
        self.page.ask("Remover modelo", f"Apagar o modelo {model.label} ({components.size_text(model.size)})?\n"
                      "Para usá-lo de novo, será preciso baixá-lo.",
                      [("Remover", lambda: self._run(
                          "Removendo…", lambda values, *_: models_manager.remove(model.path, values), self._removed))])

    def _removed(self, size):
        self.page.say(f"Modelo removido. Espaço liberado: {components.size_text(size)}.", "success", self.notice)
        self.refresh()
