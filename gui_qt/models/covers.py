"""Capas dos vídeos em memória. A pintura consulta; quem lê, baixa e extrai é a ponte."""

from collections import OrderedDict

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap

from app import covers

MEMORY_LIMIT = 64 * 1024 * 1024
RUNNING = 2  # das quatro tarefas da ponte, duas ficam sempre livres para as telas
WAITING = 40  # mais que uma tela cheia; na rolagem rápida, o que já passou sai da espera


def _load(video_id, known, stop):
    """Decodifica fora da thread da tela; só a cópia para o QPixmap é feita nela."""
    cover = covers.load(video_id, known=known, stopped=stop.is_set)
    return cover.key, None if cover.data is None else QImage.fromData(cover.data)


class Covers(QObject):
    """Um por janela. Tudo é guardado pelo vídeo, nunca pela posição do cartão."""

    ready = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.bridge = window.bridge
        self.size = 0
        self._images = OrderedDict()  # vídeo -> (chave, imagem ou None); a usada por último no fim
        self._fresh = set()  # já conferidos desde a última mudança da lista
        self._waiting = OrderedDict()  # vídeo -> pintura que o pediu; a última pintura é a tela atual
        self._paint = 0
        self._running = {}  # vídeo -> rodada em que foi pedido
        self._round = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._start)

    @classmethod
    def of(cls, window):
        return window.findChild(cls) or cls(window)

    def begin_paint(self):
        # A rolagem pode pintar várias vezes antes de o temporizador disparar.
        self._paint += 1

    def image(self, item, _size=None):
        """Chamado na pintura: responde com o que há e pede o que falta."""
        video = item.get("video_id")
        if video is None:
            return None
        if video not in self._fresh and video not in self._running:
            self._waiting[video] = self._paint
            self._waiting.move_to_end(video)
            if len(self._waiting) > WAITING:
                self._waiting.popitem(last=False)
            if not self._timer.isActive():
                self._timer.start(0)
        if video not in self._images:
            return None
        self._images.move_to_end(video)
        return self._images[video][1]

    def recheck(self):
        """A lista foi relida: o arquivo ou o endereço da capa podem ter mudado."""
        self._round += 1
        self._fresh.clear()

    def _next(self):
        """O que está na tela primeiro, de cima para baixo."""
        last = next(reversed(self._waiting.values()))
        video = next(video for video, paint in self._waiting.items() if paint == last)
        del self._waiting[video]
        return video

    def _start(self):
        while self._waiting and len(self._running) < RUNNING:
            video = self._next()
            known = self._images.get(video, ("", None))[0]
            try:
                request = self.bridge.submit(
                    self, lambda stop, _publish, video=video, known=known: _load(video, known, stop))
            except RuntimeError:  # janela fechando
                self._waiting.clear()
                return
            self._running[video] = self._round
            request.result.connect(lambda result, video=video: self._loaded(video, *result))
            request.error.connect(lambda _exc, video=video: self._done(video))

    def _done(self, video):
        if self._running.pop(video) == self._round:
            self._fresh.add(video)
        else:
            # A pintura da nova lista pulou este vídeo porque ainda estava em carga.
            # Mesmo um erro ou 404 deve dar à área visível a chance de pedi-lo de novo.
            self.ready.emit()
        self._start()

    def _loaded(self, video, key, image):
        if self._running[video] != self._round:
            self._done(video)
            return
        known, old = self._images.get(video, ("", None))
        if image is not None and image.isNull():
            key, image = "", None
        if image is not None or key != known:
            self._forget(video)
            if image is not None:
                self._images[video] = key, QPixmap.fromImage(image)
                self.size += image.width() * image.height() * 4
                while self.size > MEMORY_LIMIT:
                    self._forget(next(iter(self._images)))
            if image is not None or old is not None:
                self.ready.emit()
        self._done(video)

    def _forget(self, video):
        _, image = self._images.pop(video, ("", None))
        if image is not None:
            self.size -= image.width() * image.height() * 4
        self._fresh.discard(video)
