"""Serviços fora da janela. A ponte e os pedidos pertencem à thread do Qt."""

from copy import deepcopy
from itertools import count
from threading import Event

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot


class Request(QObject):
    result = Signal(object)
    progress = Signal(object)
    error = Signal(object)
    cancelled = Signal()

    def __init__(self, owner):
        super().__init__()
        self.stop = Event()
        if owner is not None:
            owner.destroyed.connect(self.cancel)

    @Slot()
    def cancel(self):
        if not self.stop.is_set():
            self.stop.set()
            self.cancelled.emit()


class _Call(QRunnable):
    def __init__(self, number, service, stop, deliver):
        super().__init__()
        self.number, self.service = number, service
        self.stop, self.deliver = stop, deliver

    def publish(self, value):
        if not self.stop.is_set():
            self.deliver(self.number, "progress", deepcopy(value))

    def run(self):
        try:
            value = None if self.stop.is_set() else self.service(self.stop, self.publish)
        except Exception as exc:
            self.deliver(self.number, "error", exc)
        else:
            self.deliver(self.number, "result", value)


class Bridge(QObject):
    _message = Signal(int, str, object)
    drained = Signal()

    def __init__(self, parent=None, *, workers=4):
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(workers)
        self._numbers = count()
        self._pending = {}
        self._closing = False
        self._forwarding = None
        self._message.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)

    def submit(self, owner, service, *, key=None):
        """service(stop: Event, publish) nunca deve acessar widgets.

        Uma chave substitui o pedido anterior do mesmo dono. Sem dono o
        pedido acompanha a vida do aplicativo (inicialização e saída).
        """
        if self._closing:
            raise RuntimeError("Ponte encerrada")
        slot = (id(owner), key)
        if key is not None:
            for previous, request in list(self._pending.values()):
                if previous == slot:
                    request.cancel()
        number = next(self._numbers)
        if owner is not None:
            owner.installEventFilter(self)
        request = Request(owner)
        self._pending[number] = slot, request
        self._pool.start(_Call(number, service, request.stop, self._message.emit))
        return request

    def eventFilter(self, owner, event):
        if event.type() != QEvent.Type.Close or event is self._forwarding:
            return False
        requests = [req for (owner_id, _), req in self._pending.values()
                    if owner_id == id(owner)]
        if not requests:
            return False
        # O filtro recebe Close antes do closeEvent. Encaminhe o mesmo evento
        # uma vez para conhecer a decisão do dono, inclusive se ele o ignorar.
        previous = self._forwarding
        self._forwarding = event
        try:
            QCoreApplication.sendEvent(owner, event)
        finally:
            self._forwarding = previous
        if event.isAccepted():
            for request in requests:
                request.cancel()
        return True

    @Slot(int, str, object)
    def _dispatch(self, number, kind, value):
        if kind == "progress":
            _, request = self._pending[number]
        else:
            _, request = self._pending.pop(number)
        if not request.stop.is_set():
            getattr(request, kind).emit(value)
        if kind != "progress":
            request.deleteLater()

    def cancel_all(self):
        for _, request in list(self._pending.values()):
            request.cancel()

    def shutdown(self):
        """Cancela o trabalho cooperativo e sinaliza a saída sem bloquear o Qt."""
        if self._closing:
            return
        self._closing = True
        self.cancel_all()
        self._drain()

    def _drain(self):
        if self._pending or not self._pool.waitForDone(0):
            QTimer.singleShot(10, self._drain)
        else:
            self.drained.emit()
