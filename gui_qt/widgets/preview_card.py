"""Prévia do que está no campo: imagem, título e duração, antes de transcrever."""

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout

from gui_qt.widgets.job_card import action, plain

SIZE = QSize(160, 90)


def clock(seconds):
    """1:02:03, ou vazio sem duração conhecida."""
    if not seconds:
        return ""
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes}:{rest:02}"


def total_time(items):
    """Soma das durações, dizendo quantas faltam."""
    known = [item.duration for item in items if item.duration]
    minutes = round(sum(known) / 60)
    text = f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{max(1, minutes)} min" if known else ""
    missing = len(items) - len(known)
    if missing and known:
        text += f" (mais {missing} sem duração informada)"
    return text or "duração não informada"


class Picture(QLabel):
    """Imagem que preenche a área, com cantos arredondados."""

    def __init__(self):
        super().__init__()
        self.setFixedSize(SIZE)
        self.image = None

    def show_image(self, image):
        self.image = image
        self.setVisible(image is not None)
        self.update()

    def paintEvent(self, event):
        if self.image is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 8, 8)
        painter.setClipPath(path)
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding)
        painter.drawPixmap(QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
                                  size.width(), size.height()).toRect(), QPixmap.fromImage(self.image))
        painter.end()


class PreviewCard(QFrame):
    asked = Signal()  # ver a prévia
    stopped = Signal()  # cancelar a busca
    choose = Signal()  # escolher os vídeos da lista

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.state = ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(14)
        self.picture = Picture()
        self.picture.setAccessibleName("Imagem do vídeo")
        layout.addWidget(self.picture)
        words = QVBoxLayout()
        words.setSpacing(4)
        self.title = plain("jobTitle", wrap=True)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.detail = plain("muted", wrap=True)
        words.addStretch()
        words.addWidget(self.title)
        words.addWidget(self.detail)
        words.addStretch()
        layout.addLayout(words, 1)
        self.see = action("Ver prévia", self.asked.emit, "Buscar título, imagem e duração")
        self.stop = action("Cancelar", self.stopped.emit, "Cancelar a prévia")
        self.pick = action("Escolher vídeos", self.choose.emit, "Escolher os vídeos da lista")
        for button in (self.see, self.stop, self.pick):
            layout.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.clear()

    def _set(self, state, title="", detail="", button=None):
        # O foco não pode sumir junto com o botão.
        focused = any(b.hasFocus() for b in (self.see, self.stop, self.pick))
        self.state = state
        self.title.setText(title[:200])
        self.title.setVisible(bool(title))
        self.detail.setText(detail)
        self.picture.show_image(None)
        for other in (self.see, self.stop, self.pick):
            other.setVisible(other is button)
        self.setVisible(bool(state))
        if focused and button is not None:
            button.setFocus()

    def clear(self):
        self._set("")

    def offer(self):
        self._set("offer", "", "Confira título, imagem e duração antes de transcrever.", self.see)

    def loading(self):
        self._set("loading", "", "Buscando a prévia…", self.stop)

    def failed(self, reason):
        self._set("failed", "", f"Sem prévia: {reason}. Você ainda pode tentar transcrever.", self.see)

    def ready(self, title, detail, many=False):
        self._set("ready", title, detail, self.pick if many else None)
