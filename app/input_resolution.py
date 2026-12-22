"""Toolkit-agnostic background input resolution service (app layer).

Resolves single URLs, YouTube playlists, watch-with-playlist-context URLs,
generic multi-site URLs, imported lists, and local file paths off the UI thread,
delivering ordered items with available metadata in bounded batches with
timeout (expiration), error handling, and cancellation.

Must never import tkinter or PySide6 so both Tk and future Qt UIs share it.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from core.url_resolver import (
    canonicalize_watch_url,
    classify_youtube_url,
    expand_generic_entries_with_metadata,
    expand_playlist_entries_with_metadata,
    is_http_url,
    is_youtube_url,
    playlist_page_url,
    video_metadata,
)


@dataclass
class ResolvedItem:
    """Single resolved input with optional playlist/media metadata."""

    url: str
    input_type: str = "url"  # "url" | "local"
    title: Optional[str] = None
    video_id: Optional[str] = None
    channel: Optional[str] = None
    duration: Optional[float] = None
    thumbnail_url: Optional[str] = None
    source_site: Optional[str] = None
    playlist_index: Optional[int] = None
    # Filled only when the request asks for details.
    playlist_title: Optional[str] = None
    duplicate: bool = False
    unavailable: Optional[str] = None  # the reason, ready to show


@dataclass
class ResolutionResult:
    """Snapshot of a background resolution request."""

    request_id: str
    status: str  # "pending" | "running" | "done" | "failed" | "cancelled" | "expired"
    kind: str  # "single_video" | "playlist" | "video_with_playlist_context" | "external" | "local" | "batch"
    items: List[ResolvedItem] = field(default_factory=list)
    error: Optional[str] = None
    batches_emitted: int = 0
    failed_count: int = 0
    errors: List[str] = field(default_factory=list)

    @property
    def urls(self) -> List[str]:
        return [item.url for item in self.items]


class ResolutionHandle:
    """Thread-safe handle for tracking and cancelling one resolution request."""

    def __init__(self, request_id: str, kind: str) -> None:
        self.request_id = request_id
        self.kind = kind
        self._lock = threading.Lock()
        self._done_event = threading.Event()
        self._cancel_event = threading.Event()
        self._status = "pending"
        self._items: List[ResolvedItem] = []
        self._error: Optional[str] = None
        self._batches_emitted = 0
        self._failed_count = 0
        self._errors: List[str] = []
        self._on_done: Optional[Callable[[ResolutionResult], None]] = None
        self._done_notified = False

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    def cancel(self) -> bool:
        """Cancel this request if still pending/running. Returns True if newly cancelled."""
        notify_cb = None
        snap = None
        with self._lock:
            if self._status in ("done", "failed", "cancelled", "expired"):
                return False
            self._cancel_event.set()
            self._status = "cancelled"
            self._error = "Cancelled"
            self._done_event.set()
            if self._on_done and not self._done_notified:
                self._done_notified = True
                notify_cb = self._on_done
                snap = self._snapshot_locked()
        if notify_cb and snap is not None:
            notify_cb(snap)
        return True

    def _mark_expired(self, timeout_seconds: float) -> bool:
        notify_cb = None
        snap = None
        with self._lock:
            if self._status in ("done", "failed", "cancelled", "expired"):
                return False
            self._cancel_event.set()
            self._status = "expired"
            self._error = f"Resolution expired after {timeout_seconds:.1f}s"
            self._done_event.set()
            if self._on_done and not self._done_notified:
                self._done_notified = True
                notify_cb = self._on_done
                snap = self._snapshot_locked()
        if notify_cb and snap is not None:
            notify_cb(snap)
        return True

    def _set_running(self) -> bool:
        with self._lock:
            if self._cancel_event.is_set() or self._status != "pending":
                return False
            self._status = "running"
            return True

    def _append_batch(self, batch: List[ResolvedItem]) -> bool:
        with self._lock:
            if self._cancel_event.is_set() or self._status != "running":
                return False
            self._items.extend(batch)
            self._batches_emitted += 1
            return True

    def _finish(self, *, status: str, error: Optional[str] = None) -> Optional[ResolutionResult]:
        notify_cb = None
        snap = None
        with self._lock:
            if self._status in ("cancelled", "expired", "done", "failed"):
                return None
            self._status = status
            self._error = error
            self._done_event.set()
            if self._on_done and not self._done_notified:
                self._done_notified = True
                notify_cb = self._on_done
                snap = self._snapshot_locked()
        if notify_cb and snap is not None:
            notify_cb(snap)
        return snap

    def _record_error(self, message: str) -> None:
        with self._lock:
            self._failed_count += 1
            self._errors.append(str(message))

    def _snapshot_locked(self) -> ResolutionResult:
        return ResolutionResult(
            request_id=self.request_id,
            status=self._status,
            kind=self.kind,
            items=list(self._items),
            error=self._error,
            batches_emitted=self._batches_emitted,
            failed_count=self._failed_count,
            errors=list(self._errors),
        )

    def snapshot(self) -> ResolutionResult:
        with self._lock:
            return self._snapshot_locked()

    def wait(self, timeout: Optional[float] = None) -> ResolutionResult:
        self._done_event.wait(timeout=timeout)
        return self.snapshot()


def _item_from_meta(meta: Dict[str, Any], default_type: str = "url") -> ResolvedItem:
    return ResolvedItem(
        url=str(meta.get("url") or ""),
        input_type=str(meta.get("input_type") or default_type),
        title=meta.get("title"),
        video_id=meta.get("video_id"),
        channel=meta.get("channel"),
        duration=meta.get("duration"),
        thumbnail_url=meta.get("thumbnail_url"),
        source_site=meta.get("source_site"),
        playlist_index=meta.get("playlist_index"),
        playlist_title=meta.get("playlist_title"),
        duplicate=bool(meta.get("duplicate")),
        unavailable=meta.get("unavailable"),
    )


def preview_image(item: ResolvedItem, stopped: Callable[[], bool] = lambda: False) -> Optional[bytes]:
    """JPEG for the preview of an item, or None. Shares the disk cache of the library covers."""
    from app import covers

    try:
        if item.thumbnail_url:
            url = item.thumbnail_url
            key = covers._key("remote", url)
            make = lambda: covers._download(url, stopped)
        else:
            state = covers._file_state(item.url) if item.input_type == "local" else None
            if state is None:
                return None
            key = covers._key("frame", *state)
            make = lambda: None if covers._job_running() else covers._frame(item.url, item.duration, stopped)
        cover = covers._cached(key, "") or covers._create(key, make, stopped)
    except covers._Stopped:
        return None
    return cover.data if cover else None


def classify_input_kind(inputs: Sequence[str]) -> str:
    cleaned = [(u or "").strip() for u in inputs if (u or "").strip()]
    if len(cleaned) != 1:
        return "batch"
    raw = cleaned[0]
    if is_youtube_url(raw):
        kind = classify_youtube_url(raw)
        if kind in ("single_video", "playlist", "video_with_playlist_context"):
            return kind
        return "external"
    if is_http_url(raw):
        return "external"
    return "local"


class InputResolutionService:
    """Shared background resolver for URLs, playlists, imported lists, and local files."""

    def __init__(self, *, default_timeout_seconds: float = 30.0, default_batch_size: int = 50) -> None:
        self.default_timeout_seconds = float(default_timeout_seconds)
        self.default_batch_size = max(1, int(default_batch_size))
        self._lock = threading.Lock()
        self._handles: Dict[str, ResolutionHandle] = {}

    def submit(
        self,
        inputs: Sequence[str],
        *,
        request_id: Optional[str] = None,
        expand_watch_list: bool = False,
        expand_external: bool = True,
        fallback_on_error: bool = False,
        details: bool = False,
        cookies_path: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        batch_size: Optional[int] = None,
        on_batch: Optional[Callable[[str, List[ResolvedItem]], None]] = None,
        on_done: Optional[Callable[[ResolutionResult], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        ydl_factory: Optional[Callable[..., Any]] = None,
    ) -> ResolutionHandle:
        """``details`` also looks up single videos and local files, and keeps the repeated and
        unavailable entries of a playlist, marked, instead of dropping or hiding them.
        """
        cleaned = [(u or "").strip() for u in inputs if (u or "").strip()]
        req_id = request_id or uuid.uuid4().hex
        kind = classify_input_kind(cleaned)
        eff_timeout = (
            self.default_timeout_seconds
            if timeout_seconds is None
            else float(timeout_seconds)
        )
        eff_batch = (
            self.default_batch_size
            if batch_size is None
            else max(1, int(batch_size))
        )

        handle = ResolutionHandle(req_id, kind)
        handle._on_done = on_done
        with self._lock:
            self._handles[req_id] = handle

        thread = threading.Thread(
            target=self._run_request,
            args=(
                handle,
                cleaned,
                expand_watch_list,
                expand_external,
                fallback_on_error,
                details,
                cookies_path,
                eff_timeout,
                eff_batch,
                on_batch,
                on_log,
                ydl_factory,
            ),
            name=f"input-resolution-{req_id[:8]}",
            daemon=True,
        )
        thread.start()
        return handle

    def _on_timeout(self, handle: ResolutionHandle, timeout_seconds: float) -> None:
        handle._mark_expired(timeout_seconds)
        with self._lock:
            self._handles.pop(handle.request_id, None)

    def cancel(self, request_id: str) -> bool:
        with self._lock:
            handle = self._handles.get(request_id)
        if handle is None:
            return False
        cancelled = handle.cancel()
        with self._lock:
            self._handles.pop(request_id, None)
        return cancelled

    def cancel_all(self) -> int:
        with self._lock:
            handles = list(self._handles.values())
            self._handles.clear()
        count = 0
        for h in handles:
            if h.cancel():
                count += 1
        return count

    def active_count(self) -> int:
        with self._lock:
            return len(self._handles)

    def _run_request(
        self,
        handle: ResolutionHandle,
        inputs: List[str],
        expand_watch_list: bool,
        expand_external: bool,
        fallback_on_error: bool,
        details: bool,
        cookies_path: Optional[str],
        timeout_seconds: float,
        batch_size: int,
        on_batch: Optional[Callable[[str, List[ResolvedItem]], None]],
        on_log: Optional[Callable[[str], None]],
        ydl_factory: Optional[Callable[..., Any]],
    ) -> None:
        def _safe_log(msg: str) -> None:
            if on_log and not handle.is_cancelled:
                try:
                    on_log(msg)
                except Exception:
                    pass

        try:
            if not handle._set_running():
                return

            pending_batch: List[ResolvedItem] = []

            def _emit_item(item: ResolvedItem) -> bool:
                if handle.is_cancelled:
                    return False
                pending_batch.append(item)
                if len(pending_batch) >= batch_size:
                    chunk = list(pending_batch)
                    pending_batch.clear()
                    if not handle._append_batch(chunk):
                        return False
                    if on_batch and not handle.is_cancelled:
                        on_batch(handle.request_id, chunk)
                return True

            for raw in inputs:
                if handle.is_cancelled:
                    return

                outcome, resolved_list, err_msg = self._resolve_single_with_timeout(
                    handle,
                    raw,
                    expand_watch_list=expand_watch_list,
                    expand_external=expand_external,
                    details=details,
                    cookies_path=cookies_path,
                    timeout_seconds=timeout_seconds,
                    logger=_safe_log,
                    ydl_factory=ydl_factory,
                )
                if handle.is_cancelled:
                    return

                if outcome == "expired":
                    if fallback_on_error:
                        handle._record_error(err_msg or f"Timeout resolving {raw}")
                        _safe_log(f"⚠️ Tempo esgotado ao resolver {raw}; mantendo link original.")
                        if not _emit_item(ResolvedItem(url=raw)):
                            return
                        continue
                    handle._mark_expired(timeout_seconds)
                    return

                if outcome == "failed":
                    if fallback_on_error:
                        handle._record_error(err_msg or f"Failed resolving {raw}")
                        _safe_log(f"⚠️ Falha ao resolver {raw}; mantendo link original.")
                        if not _emit_item(ResolvedItem(url=raw)):
                            return
                        continue
                    handle._finish(status="failed", error=err_msg)
                    return

                if not resolved_list and fallback_on_error:
                    handle._record_error(f"Empty resolution for {raw}")
                    _safe_log(f"⚠️ Playlist sem entradas ({raw}); mantendo link original.")
                    if not _emit_item(ResolvedItem(url=raw)):
                        return
                    continue

                for item in resolved_list:
                    if not _emit_item(item):
                        return

            if pending_batch:
                chunk = list(pending_batch)
                pending_batch.clear()
                if not handle._append_batch(chunk):
                    return
                if on_batch and not handle.is_cancelled:
                    on_batch(handle.request_id, chunk)

            handle._finish(status="done")
        except Exception as exc:
            handle._finish(status="failed", error=str(exc))
        finally:
            with self._lock:
                self._handles.pop(handle.request_id, None)

    def _needs_network(
        self, raw: str, *, expand_watch_list: bool, expand_external: bool, details: bool = False
    ) -> bool:
        if not raw or not is_http_url(raw):
            return False
        if is_youtube_url(raw):
            kind = classify_youtube_url(raw)
            if kind == "playlist":
                return True
            if kind == "video_with_playlist_context":
                return bool(expand_watch_list or details)
            return bool(details and kind == "single_video")
        return bool(expand_external)

    def _resolve_single_with_timeout(
        self,
        handle: ResolutionHandle,
        raw: str,
        *,
        expand_watch_list: bool,
        expand_external: bool,
        details: bool,
        cookies_path: Optional[str],
        timeout_seconds: float,
        logger: Callable[[str], None],
        ydl_factory: Optional[Callable[..., Any]],
    ):
        """Resolve one input with a per-entry timeout (not shared across the whole list)."""
        if not self._needs_network(
            raw, expand_watch_list=expand_watch_list, expand_external=expand_external, details=details
        ):
            try:
                items = self._resolve_single(
                    raw,
                    expand_watch_list=expand_watch_list,
                    expand_external=expand_external,
                    details=details,
                    cookies_path=cookies_path,
                    logger=logger,
                    ydl_factory=ydl_factory,
                )
                return "ok", items, None
            except Exception as exc:
                return "failed", [], str(exc)

        done_ev = threading.Event()
        entry_expired = threading.Event()
        box: Dict[str, Any] = {"items": [], "error": None}

        def _entry_cancel_check() -> bool:
            return handle.is_cancelled or entry_expired.is_set()

        def _worker() -> None:
            try:
                box["items"] = self._resolve_single(
                    raw,
                    expand_watch_list=expand_watch_list,
                    expand_external=expand_external,
                    details=details,
                    cookies_path=cookies_path,
                    logger=logger,
                    ydl_factory=ydl_factory,
                    cancel_check=_entry_cancel_check,
                    timeout_seconds=timeout_seconds if timeout_seconds > 0 else None,
                )
            except Exception as exc:
                box["error"] = str(exc)
            finally:
                done_ev.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        deadline = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None
        while not done_ev.is_set():
            if handle.is_cancelled:
                entry_expired.set()
                t.join(timeout=0.05)
                return "cancelled", [], None
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    entry_expired.set()
                    t.join(timeout=0.05)
                    return "expired", [], f"Resolution expired after {timeout_seconds:.1f}s"
                done_ev.wait(timeout=min(0.05, rem))
            else:
                done_ev.wait(timeout=0.05)

        if box["error"] is not None:
            return "failed", [], box["error"]
        return "ok", box["items"], None

    def _resolve_single(
        self,
        raw: str,
        *,
        expand_watch_list: bool,
        expand_external: bool = True,
        details: bool = False,
        cookies_path: Optional[str] = None,
        logger: Callable[[str], None] = lambda _m: None,
        ydl_factory: Optional[Callable[..., Any]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        timeout_seconds: Optional[float] = None,
    ) -> List[ResolvedItem]:
        if not raw:
            return []

        if not is_http_url(raw):
            p = Path(raw).expanduser()
            item = ResolvedItem(url=str(p) if p.exists() else raw, input_type="local")
            if details:
                from core.media_converter import probe_media

                item.title, item.duration = p.name, probe_media(p).get("duration")
            return [item]

        if is_youtube_url(raw):
            kind = classify_youtube_url(raw)
            if kind == "playlist":
                entries = expand_playlist_entries_with_metadata(
                    raw,
                    details=details,
                    cookies_path=cookies_path,
                    logger=logger,
                    ydl_factory=ydl_factory,
                    cancel_check=cancel_check,
                    timeout_seconds=timeout_seconds,
                )
                return [_item_from_meta(m) for m in entries]

            if kind == "video_with_playlist_context":
                if expand_watch_list:
                    pl = playlist_page_url(raw)
                    entries = expand_playlist_entries_with_metadata(
                        pl,
                        details=details,
                        cookies_path=cookies_path,
                        logger=logger,
                        ydl_factory=ydl_factory,
                        cancel_check=cancel_check,
                        timeout_seconds=timeout_seconds,
                    )
                    # Vazio quando a consulta falha: o vídeo sozinho não é o que foi pedido.
                    return [_item_from_meta(m) for m in entries]

            if details and kind in ("single_video", "video_with_playlist_context"):
                meta = video_metadata(
                    raw,
                    cookies_path=cookies_path,
                    ydl_factory=ydl_factory,
                    cancel_check=cancel_check,
                    timeout_seconds=timeout_seconds,
                )
                return [_item_from_meta(meta)]

            if kind in ("single_video", "video_with_playlist_context"):
                return [ResolvedItem(url=canonicalize_watch_url(raw), source_site="youtube")]

            return [ResolvedItem(url=raw, source_site="youtube")]

        # Non-YouTube HTTP(S): keep original without network when expand_external=False
        if not expand_external:
            return [ResolvedItem(url=raw)]

        entries = expand_generic_entries_with_metadata(
            raw,
            details=details,
            cookies_path=cookies_path,
            logger=logger,
            ydl_factory=ydl_factory,
            cancel_check=cancel_check,
            timeout_seconds=timeout_seconds,
        )
        return [_item_from_meta(m) for m in entries]
