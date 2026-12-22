"""Andamento de um trabalho. Só desenha; quem consulta os serviços é a página."""

from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from gui_qt.widgets.job_log import JobLog

_MARKS = {"done": "✓ ", "failed": "✕ ", "active": "", "pending": ""}


def plain(name=None, wrap=False):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    label.setWordWrap(wrap)
    if name:
        label.setObjectName(name)
    return label


def action(text, callback, tip=None):
    button = QPushButton(text)
    button.setAccessibleName(tip or text)
    button.setToolTip(tip or text)
    button.setMinimumHeight(34)
    button.clicked.connect(lambda *_: callback())
    return button


class JobCard(QFrame):
    cancel = Signal()
    pause = Signal()
    terminate = Signal()
    save = Signal()
    erase = Signal()
    expanded = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self._title = ""
        self._marks = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 14, 20, 14)
        layout.setSpacing(8)
        top = QHBoxLayout()
        self.title = plain("jobTitle")
        self.button = action("Cancelar", self.cancel.emit, "Cancelar o trabalho")
        self.stalled = action("Encerrar…", self.terminate.emit, "Encerrar o trabalho sem resposta")
        self.stalled.hide()
        self.hold = action("Pausar", self.pause.emit, "Pausar o download e continuar depois")
        self.hold.hide()
        top.addWidget(self.title, 1)
        top.addWidget(self.stalled)
        top.addWidget(self.hold)
        top.addWidget(self.button)
        layout.addLayout(top)
        row = QHBoxLayout()
        row.setSpacing(22)
        self.stages = QLabel()
        self.stages.setTextFormat(Qt.TextFormat.RichText)
        self.message = plain("muted")
        self.message.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.stages)
        row.addWidget(self.message, 1)
        layout.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        self.bar.setAccessibleName("Progresso da etapa")
        layout.addWidget(self.bar)
        self.status = plain("jobStatus", wrap=True)
        layout.addWidget(self.status)
        self.stats = plain("muted", wrap=True)
        layout.addWidget(self.stats)
        tools = QHBoxLayout()
        self.toggle = action("Mostrar detalhes técnicos", self._toggle)
        self.toggle.setObjectName("plainButton")
        self.save_button = action("Salvar log", self.save.emit, "Salvar log em arquivo")
        self.erase_button = action("Limpar log", self.erase.emit)
        tools.addWidget(self.toggle)
        tools.addStretch()
        tools.addWidget(self.save_button)
        tools.addWidget(self.erase_button)
        layout.addLayout(tools)
        self.details = QWidget()
        inner = QHBoxLayout(self.details)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(12)
        self.log = JobLog()
        self.technical = QLabel("Sem dados técnicos ainda.")
        self.technical.setTextFormat(Qt.TextFormat.RichText)
        self.technical.setWordWrap(True)
        self.technical.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.technical.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        area = QScrollArea()
        area.setObjectName("technical")
        area.setAccessibleName("Detalhes técnicos")
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setWidget(self.technical)
        inner.addWidget(self.log, 3)
        inner.addWidget(area, 2)
        self.details.setFixedHeight(240)
        layout.addWidget(self.details)
        self._show_details(False)

    def _toggle(self):
        self._show_details(self.details.isHidden())

    def _show_details(self, visible):
        self.details.setVisible(visible)
        self.save_button.setVisible(visible)
        self.erase_button.setVisible(visible)
        text = "Ocultar detalhes técnicos" if visible else "Mostrar detalhes técnicos"
        self.toggle.setText(text)
        self.toggle.setAccessibleName(text)
        self.toggle.setToolTip(text)
        self.expanded.emit(visible)

    def set_colors(self, accent, muted, danger, dark):
        self._colors = {"done": accent, "active": accent, "pending": muted, "failed": danger}
        self._marks = None
        self.log.set_dark(dark)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.set_title(self._title)

    def set_title(self, value):
        self._title = value
        self.title.setToolTip(value)
        self.title.setText(self.title.fontMetrics().elidedText(
            value, Qt.TextElideMode.ElideMiddle, max(60, self.title.width())))

    def set_status(self, text, level="info"):
        self.status.setText(text)
        self.status.setVisible(bool(text))
        if self.status.property("level") != level:
            self.status.setProperty("level", level)
            self.status.style().polish(self.status)

    def show_progress(self, progress, running=True):
        if progress.stages != self._marks:
            self._marks = progress.stages
            self.stages.setText("&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;".join(
                f'<span style="color:{self._colors[state]};'
                f'font-weight:{700 if state == "active" else 500}">{_MARKS[state]}{escape(name)}</span>'
                for _, name, state in progress.stages))
            names = {"done": "concluída", "active": "em andamento", "pending": "pendente", "failed": "com falha"}
            self.stages.setAccessibleName(", ".join(
                f"{name} {names[state]}" for _, name, state in progress.stages))
        percent = progress.percent
        message = progress.message
        if percent is not None:
            message = f"{message}  {percent}%".strip()
        self.message.setText(message)
        if percent is None and running:
            self.bar.setRange(0, 0)  # atividade, sem número
        else:
            self.bar.setRange(0, 100)
            if percent is not None:
                self.bar.setValue(percent)
            elif progress.stages and all(state == "done" for *_, state in progress.stages):
                self.bar.setValue(100)
            else:
                self.bar.setValue(0)
        self.stats.setText("   ·   ".join(f"{name}: {value}" for name, value in progress.stats))
        if progress.details:
            self.technical.setText("".join(
                f"<p style='margin:0 0 8px 0'><b>{escape(section)}</b><br>"
                + "<br>".join(f"{escape(name)}: {escape(value)}" for name, value in rows) + "</p>"
                for section, rows in progress.details))

    def wait(self, text):
        """Nada em execução ainda: sem etapas nem movimento."""
        self.hold.hide()
        self._marks = None
        self.stages.clear()
        self.message.clear()
        self.stats.clear()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.set_status(text)
