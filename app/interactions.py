"""Process-wide asynchronous confirmation / interaction service (QT-02C, contract §7).

Toolkit-agnostic: never imports tkinter or PySide6.
The GUI registers ONE process-wide handler before creating or resuming any job (V-07).
The executor calls ``request_interaction(...)`` from its worker thread and waits
without blocking the UI thread.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


DEFAULT_INTERACTION_TIMEOUT_SECONDS = 600.0

INTERACTION_SPECS: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "duplicate_url": (("reprocess", "skip"), "skip"),
    "duplicate_video": (("reprocess", "skip"), "skip"),
    "duplicate_audio": (("reprocess", "skip"), "skip"),
    "quality_above_limit": (("accept", "decline"), "decline"),
    "cpu_fallback": (("accept", "decline"), "decline"),
    "reencode_required": (("accept", "decline"), "decline"),
}

INTERACTION_KINDS = frozenset(INTERACTION_SPECS.keys())

SAFE_DEFAULTS: Dict[str, str] = {
    kind: spec[1] for kind, spec in INTERACTION_SPECS.items()
}


@dataclass(frozen=True)
class InteractionRequest:
    """Immutable confirmation request sent to the registered UI handler."""

    id: str
    job_id: Optional[str]
    kind: str
    title: str
    message: str
    data: Dict[str, Any] = field(default_factory=dict)
    options: Tuple[str, ...] = ()
    default_option: str = "decline"
    timeout_seconds: float = DEFAULT_INTERACTION_TIMEOUT_SECONDS
    created_at: float = 0.0
    expires_at: float = 0.0


@dataclass(frozen=True)
class InteractionOutcome:
    """Result of waiting for an interaction request."""

    request_id: str
    option: str
    reason: str  # "answered" | "timeout" | "cancelled" | "shutdown" | "no_handler" | "handler_error"

    @property
    def accepted(self) -> bool:
        return self.option in ("reprocess", "accept")


class _PendingInteraction:
    __slots__ = ("request", "event", "answer", "reason", "resolved")

    def __init__(self, request: InteractionRequest) -> None:
        self.request = request
        self.event = threading.Event()
        self.answer: Optional[str] = None
        self.reason: Optional[str] = None
        self.resolved: bool = False


class InteractionManager:
    """Process-wide interaction coordinator with single handler and first-answer-wins semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handler: Optional[Callable[[InteractionRequest], None]] = None
        self._pending: Dict[str, _PendingInteraction] = {}
        self._shutting_down: bool = False

    def register_handler(self, handler: Callable[[InteractionRequest], None]) -> None:
        if not callable(handler):
            raise TypeError("Interaction handler must be callable")
        with self._lock:
            self._handler = handler
            self._shutting_down = False

    def unregister_handler(self, handler: Optional[Callable[[InteractionRequest], None]] = None) -> None:
        with self._lock:
            if handler is None or self._handler is handler:
                self._handler = None

    def has_handler(self) -> bool:
        with self._lock:
            return self._handler is not None

    def list_pending(self, job_id: Optional[str] = None) -> List[InteractionRequest]:
        with self._lock:
            items = [p.request for p in self._pending.values() if not p.resolved]
        if job_id is not None:
            items = [r for r in items if r.job_id == job_id]
        return items

    def answer(self, request_id: str, option: str) -> bool:
        """Record the first valid answer for a pending request.

        Returns True iff this call resolved the request with a valid option.
        Repeat, late, unknown, or invalid answers return False without effect.
        """
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is None or pending.resolved:
                return False
            if option not in pending.request.options:
                return False
            pending.answer = option
            pending.reason = "answered"
            pending.resolved = True
            pending.event.set()
            return True

    def cancel_job(self, job_id: str) -> int:
        """Immediately unblock all pending requests for ``job_id`` with safe defaults."""
        count = 0
        with self._lock:
            for pending in list(self._pending.values()):
                if pending.request.job_id == job_id and not pending.resolved:
                    pending.answer = pending.request.default_option
                    pending.reason = "cancelled"
                    pending.resolved = True
                    pending.event.set()
                    count += 1
        return count

    def shutdown(self) -> int:
        """Mark shutting down and unblock all pending requests immediately."""
        count = 0
        with self._lock:
            self._shutting_down = True
            for pending in list(self._pending.values()):
                if not pending.resolved:
                    pending.answer = pending.request.default_option
                    pending.reason = "shutdown"
                    pending.resolved = True
                    pending.event.set()
                    count += 1
        return count

    def reset(self) -> None:
        """Reset shutdown flag, clear pending requests and handler (for tests / restart)."""
        with self._lock:
            self._shutting_down = False
            self._handler = None
            for pending in list(self._pending.values()):
                if not pending.resolved:
                    pending.answer = pending.request.default_option
                    pending.reason = "shutdown"
                    pending.resolved = True
                    pending.event.set()
            self._pending.clear()

    def request(
        self,
        kind: str,
        *,
        job_id: Optional[str] = None,
        title: str = "",
        message: str = "",
        data: Optional[Dict[str, Any]] = None,
        options: Optional[Tuple[str, ...]] = None,
        default_option: Optional[str] = None,
        timeout_seconds: float = DEFAULT_INTERACTION_TIMEOUT_SECONDS,
        cancel_check: Optional[Callable[[], bool]] = None,
        logger: Optional[Callable[[str], None]] = None,
    ) -> InteractionOutcome:
        if kind not in INTERACTION_SPECS:
            raise ValueError(f"Unknown interaction kind: {kind!r}")
        spec_opts, spec_default = INTERACTION_SPECS[kind]
        eff_opts = tuple(options) if options is not None else spec_opts
        eff_default = default_option if default_option is not None else spec_default
        if eff_default not in eff_opts:
            raise ValueError(f"default_option {eff_default!r} not in options {eff_opts!r}")

        req_id = uuid.uuid4().hex
        now = time.time()
        eff_timeout = max(0.0, float(timeout_seconds))
        req = InteractionRequest(
            id=req_id,
            job_id=job_id,
            kind=kind,
            title=title,
            message=message,
            data=dict(data or {}),
            options=eff_opts,
            default_option=eff_default,
            timeout_seconds=eff_timeout,
            created_at=now,
            expires_at=now + eff_timeout,
        )

        def _log(msg: str) -> None:
            if logger:
                try:
                    logger(msg)
                except Exception:
                    pass

        if cancel_check and cancel_check():
            return InteractionOutcome(request_id=req_id, option=eff_default, reason="cancelled")

        with self._lock:
            if self._shutting_down:
                return InteractionOutcome(request_id=req_id, option=eff_default, reason="shutdown")
            handler = self._handler
            if handler is None:
                _log(
                    f"ℹ️ Confirmação '{kind}' sem manipulador ativo; "
                    f"aplicando padrão seguro '{eff_default}'."
                )
                return InteractionOutcome(request_id=req_id, option=eff_default, reason="no_handler")
            pending = _PendingInteraction(req)
            self._pending[req_id] = pending

        try:
            try:
                handler(req)
            except Exception as exc:
                with self._lock:
                    if not pending.resolved:
                        pending.answer = eff_default
                        pending.reason = "handler_error"
                        pending.resolved = True
                        pending.event.set()
                _log(
                    f"⚠️ Erro no manipulador de confirmação '{kind}' ({exc}); "
                    f"aplicando padrão seguro '{eff_default}'."
                )
                return InteractionOutcome(request_id=req_id, option=eff_default, reason="handler_error")

            deadline = time.monotonic() + eff_timeout
            while not pending.event.is_set():
                if cancel_check and cancel_check():
                    with self._lock:
                        if not pending.resolved:
                            pending.answer = eff_default
                            pending.reason = "cancelled"
                            pending.resolved = True
                            pending.event.set()
                    break
                with self._lock:
                    if self._shutting_down and not pending.resolved:
                        pending.answer = eff_default
                        pending.reason = "shutdown"
                        pending.resolved = True
                        pending.event.set()
                        break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    with self._lock:
                        if not pending.resolved:
                            pending.answer = eff_default
                            pending.reason = "timeout"
                            pending.resolved = True
                            pending.event.set()
                    _log(
                        f"⏱️ Confirmação '{kind}' expirou após {eff_timeout:.0f}s; "
                        f"aplicando padrão seguro '{eff_default}'."
                    )
                    break
                pending.event.wait(timeout=min(0.1, rem))

            with self._lock:
                final_option = pending.answer if pending.answer is not None else eff_default
                final_reason = pending.reason or "timeout"
            return InteractionOutcome(request_id=req_id, option=final_option, reason=final_reason)
        finally:
            with self._lock:
                self._pending.pop(req_id, None)


_default_manager = InteractionManager()


def register_handler(handler: Callable[[InteractionRequest], None]) -> None:
    _default_manager.register_handler(handler)


def unregister_handler(handler: Optional[Callable[[InteractionRequest], None]] = None) -> None:
    _default_manager.unregister_handler(handler)


def has_handler() -> bool:
    return _default_manager.has_handler()


def answer(request_id: str, option: str) -> bool:
    return _default_manager.answer(request_id, option)


def request_interaction(
    kind: str,
    *,
    job_id: Optional[str] = None,
    title: str = "",
    message: str = "",
    data: Optional[Dict[str, Any]] = None,
    options: Optional[Tuple[str, ...]] = None,
    default_option: Optional[str] = None,
    timeout_seconds: float = DEFAULT_INTERACTION_TIMEOUT_SECONDS,
    cancel_check: Optional[Callable[[], bool]] = None,
    logger: Optional[Callable[[str], None]] = None,
) -> InteractionOutcome:
    return _default_manager.request(
        kind,
        job_id=job_id,
        title=title,
        message=message,
        data=data,
        options=options,
        default_option=default_option,
        timeout_seconds=timeout_seconds,
        cancel_check=cancel_check,
        logger=logger,
    )


def cancel_job_interactions(job_id: str) -> int:
    return _default_manager.cancel_job(job_id)


def shutdown_interactions() -> int:
    return _default_manager.shutdown()


def reset_interactions() -> None:
    _default_manager.reset()


def list_pending_interactions(job_id: Optional[str] = None) -> List[InteractionRequest]:
    return _default_manager.list_pending(job_id=job_id)
