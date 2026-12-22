"""Job queue and worker bridge (application layer)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from app.interactions import cancel_job_interactions, shutdown_interactions
from app.job_options import snapshot_global_options
from app.models import Job, job_from_row
from core.download_process import PausedDownload
from database import (
    LOG_TAIL_MAX_CHARS,
    JobOwnershipLostError,
    _connect,
    append_stored_job_log,
    cancel_job_atomic,
    claim_next_queued_job,
    claim_specific_queued_job,
    clear_job_child_process,
    count_compatible_active_jobs,
    extend_job_log,
    count_jobs_by_status,
    ensure_database_ready,
    fail_orphan_running_jobs,
    finalize_job,
    force_terminate_stalled_job,
    get_batch_row,
    get_job_cancel_requested,
    get_job_row,
    get_next_queued_job_id,
    get_process_identity,
    init_database,
    insert_job,
    is_job_still_owned,
    list_job_rows,
    list_stalled_running_jobs,
    set_job_child_process,
    touch_job_heartbeat,
    update_job_fields,
)
from utils.runtime_stats import (
    begin_child_shutdown,
    reset_child_shutdown,
    reset_current_job_child_context,
    set_current_job_child_context,
    stop_active_children,
    stop_job_children,
)

JOB_LEASE_SECONDS = 120
JOB_HEARTBEAT_SECONDS = 10.0
JOB_CANCEL_POLL_SECONDS = 0.5
_WORKER_TOKEN = uuid.uuid4().hex

_lock = threading.RLock()
_claim_lock = threading.Lock()
_worker_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_active_worker = None  # TranscriberWorker instance while running
_active_worker_job_id: Optional[str] = None
_active_local_job_ids: set = set()
_process_fn: Optional[Callable[[Job], Dict[str, Any]]] = None
# Per-job hooks for GUI (confirm dialogs, queue row updates)
_job_hooks: Dict[str, Dict[str, Any]] = {}
# In-memory live progress & log buffers for jobs owned by THIS worker process.
# In-process readers (get_job / list_jobs) see the latest progress/log immediately.
# External processes (CLI or API) read the SQLite copy flushed on each heartbeat
# (every JOB_HEARTBEAT_SECONDS, default 10 s) plus write latency, and on terminal
# state transitions.
_live_lock = threading.Lock()
_live_buffers: Dict[str, Dict[str, Any]] = {}


def _merge_progress_state(
    prev: Optional[Dict[str, Any]], progress: Dict[str, Any]
) -> Dict[str, Any]:
    state: Dict[str, Any] = {"by_stage": {}, "last": dict(progress)}
    if isinstance(prev, dict):
        if "by_stage" in prev and isinstance(prev.get("by_stage"), dict):
            state["by_stage"] = dict(prev["by_stage"])
        elif prev.get("stage"):
            state["by_stage"] = {str(prev["stage"]): dict(prev)}

    stage = progress.get("stage")
    if stage:
        state["by_stage"][str(stage)] = dict(progress)
    else:
        state["by_stage"]["_raw"] = dict(progress)
    return state


class LogDelta(NamedTuple):
    lines: Tuple[str, ...]
    lost: bool = False
    stale: bool = False


class JobLogReader:
    """One cursor per consumer. Feed snapshots from get_job or list_jobs."""

    def __init__(self):
        self.job_id = None
        self.position = 0

    def read(self, job: Job) -> LogDelta:
        if job.id != self.job_id:
            self.job_id = job.id
            self.position = 0

        tail = job.log_tail or ""
        # Before schema v2 the only known position was the length of the tail.
        end = job.log_position if job.log_position is not None else len(tail)
        if end < self.position:
            # A SELECT can precede the final flush but reach the overlay after
            # buffer release. Never rewind to that older heartbeat.
            return LogDelta((), stale=True)
        if end == self.position:
            return LogDelta(())

        start = end - len(tail)
        offset = max(0, self.position - start)
        lost = self.position < start
        self.position = end
        return LogDelta(tuple(tail[offset:].splitlines()), lost=lost)


def _init_live_buffer(
    job_id: str,
    *,
    initial_progress: Optional[Dict[str, Any]],
    initial_log_tail: Optional[str],
    initial_log_position: Optional[int] = None,
) -> None:
    prog_copy: Optional[Dict[str, Any]] = None
    if isinstance(initial_progress, dict):
        prog_copy = dict(initial_progress)
        if isinstance(prog_copy.get("by_stage"), dict):
            prog_copy["by_stage"] = dict(prog_copy["by_stage"])
    with _live_lock:
        _live_buffers[job_id] = {
            "worker_id": _current_worker_id(),
            "progress": prog_copy,
            "log_tail": initial_log_tail or "",
            "log_position": (
                initial_log_position if initial_log_position is not None else len(initial_log_tail or "")
            ),
        }


def _snapshot_live_buffer(job_id: str, *, include_position=False):
    with _live_lock:
        buf = _live_buffers.get(job_id)
        if buf is None:
            return None
        prog = buf["progress"]
        prog_json = json.dumps(prog, default=str) if prog is not None else None
        if include_position:
            return prog_json, buf["log_tail"], buf["log_position"]
        return prog_json, buf["log_tail"]


def _release_live_buffer(job_id: str) -> None:
    with _live_lock:
        _live_buffers.pop(job_id, None)


def _overlay_live_buffer(job: Job, row_worker_id=None, heartbeat_at=None) -> Job:
    # cancel_job marks cancel_requested_at on running rows (or status='cancelled' on legacy rows)
    # before the worker flushes "Job cancelled". Don't wait forever for an abandoned cancellation.
    cancelling = (
        (job.status == "cancelled" or job.cancel_requested_at is not None)
        and job.finished_at is None
    )
    if cancelling and row_worker_id and heartbeat_at:
        age = datetime.now(heartbeat_at.tzinfo) - heartbeat_at
        job.log_pending = age.total_seconds() < JOB_LEASE_SECONDS
    with _live_lock:
        buf = _live_buffers.get(job.id)
        if buf is None or row_worker_id != buf["worker_id"]:
            return job
        prog = buf["progress"]
        if isinstance(prog, dict):
            prog_copy = dict(prog)
            if isinstance(prog_copy.get("by_stage"), dict):
                prog_copy["by_stage"] = {
                    k: (dict(v) if isinstance(v, dict) else v)
                    for k, v in prog_copy["by_stage"].items()
                }
            if isinstance(prog_copy.get("last"), dict):
                prog_copy["last"] = dict(prog_copy["last"])
            job.progress = prog_copy
        job.log_pending = cancelling
        job.log_tail = buf["log_tail"]
        job.log_position = buf["log_position"]
        return job


# Authoritative registry of actually implemented job executors by (kind, contract_version).
# Only registered pairs can be claimed (transcribe v1/v2 and convert v2).
REGISTERED_EXECUTORS: Dict[Tuple[str, int], Callable[[Job], Dict[str, Any]]] = {}
INCOMPATIBLE_JOB_NOTICE = "precisa de versão mais nova"


def get_registered_executors() -> List[Tuple[str, int]]:
    return list(REGISTERED_EXECUTORS.keys())


def is_job_compatible(kind: str, contract_version: int) -> bool:
    try:
        return (str(kind), int(contract_version)) in REGISTERED_EXECUTORS
    except (TypeError, ValueError):
        return False


def _current_worker_id() -> str:
    return f"{os.getpid()}:{_WORKER_TOKEN}"


def _ensure_db():
    ensure_database_ready()


def set_job_hooks(
    job_id: str,
    *,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    queue_status_callback: Optional[Callable[[Any, str], None]] = None,
) -> None:
    """Attach GUI callbacks for a job (confirm reprocess, queue status)."""
    with _lock:
        hooks = _job_hooks.setdefault(job_id, {})
        if confirm_callback is not None:
            hooks["confirm"] = confirm_callback
        if queue_status_callback is not None:
            hooks["queue_status"] = queue_status_callback


def clear_job_hooks(job_id: str) -> None:
    with _lock:
        _job_hooks.pop(job_id, None)


def has_active_work() -> bool:
    """True if any job is running or any compatible job is queued.

    Incompatible queued jobs are intentionally excluded here so they do not block
    normal UI/close flows, while database restore still guards against ALL queued rows.
    """
    _ensure_db()
    return count_compatible_active_jobs(get_registered_executors()) > 0


def _snapshot_asr_preprocess_preset() -> str:
    """Freeze current Settings preset for a new job (invalid → off)."""
    from core.audio import normalize_asr_preprocess_preset
    from database import get_setting

    raw = get_setting("asr_audio_preprocess")
    normalized = normalize_asr_preprocess_preset(raw)
    if raw is not None and str(raw).strip() and normalized == "off" and str(raw).strip().lower() != "off":
        # Legacy invalid values normalize silently to off at job boundary
        pass
    return normalized


def create_job(
    *,
    url: Optional[str] = None,
    path: Optional[str] = None,
    auto_start: bool = True,
    options: Optional[Dict[str, Any]] = None,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    job_id: Optional[str] = None,
) -> str:
    """Enqueue a job. Exactly one of url or path required. Returns job_id.

    Freezes effective v2 options at enqueue time (contract section 4).
    """
    _ensure_db()
    if bool(url) == bool(path):
        raise ValueError("Provide exactly one of url or path")

    if url:
        input_type = "url"
        input_value = url.strip()
        if not input_value:
            raise ValueError("url is empty")
    else:
        input_type = "local"
        input_value = str(Path(path).expanduser())
        if not input_value:
            raise ValueError("path is empty")

    jid = job_id or str(uuid.uuid4())
    frozen_options = snapshot_global_options(overrides=options)
    if confirm_callback is not None:
        set_job_hooks(jid, confirm_callback=confirm_callback)
    insert_job(
        jid,
        input_type,
        input_value,
        status="queued",
        options_json=json.dumps(frozen_options),
        kind="transcribe",
        contract_version=2,
    )
    if auto_start:
        start_worker_loop()
    return jid


def create_batch_job(
    items: List[Any],
    *,
    auto_start: bool = True,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    queue_status_callback: Optional[Callable[[Any, str], None]] = None,
    options: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Enqueue a batch of items processed by one TranscriberWorker.run (legacy compatibility).

    Each item may be:
      - str URL
      - (queue_id, url)
      - (queue_id, path_or_url, type) with type in {None, 'url', 'local'}
    """
    _ensure_db()
    if not items:
        raise ValueError("items is empty")

    normalized: List[Any] = []
    for item in items:
        if isinstance(item, (tuple, list)):
            normalized.append(list(item))
        else:
            normalized.append(str(item).strip())

    job_id = str(uuid.uuid4())
    frozen_options = snapshot_global_options(overrides=options)
    if confirm_callback or queue_status_callback:
        set_job_hooks(
            job_id,
            confirm_callback=confirm_callback,
            queue_status_callback=queue_status_callback,
        )
    insert_job(
        job_id,
        "batch",
        json.dumps(normalized, default=str),
        status="queued",
        expanded_count=len(normalized),
        options_json=json.dumps(frozen_options),
        kind="transcribe",
        contract_version=2,
    )
    if auto_start:
        start_worker_loop()
    return job_id


def _job_snapshot(row) -> Job:
    owner = row[14] if len(row) > 14 else None
    heartbeat = row[15] if len(row) > 15 else None
    job = _overlay_live_buffer(job_from_row(row), owner, heartbeat)
    if job.status == "queued" and not is_job_compatible(job.kind, job.contract_version):
        job.compatibility_notice = INCOMPATIBLE_JOB_NOTICE
    return job


def get_job(job_id: str) -> Optional[Job]:
    """Return job by id.

    When the job is actively running in this process, progress and log_tail are
    served from the in-memory live buffer. External processes (CLI/API) see the
    SQLite snapshot flushed on each heartbeat (up to JOB_HEARTBEAT_SECONDS +
    write time) and on terminal completion.
    """
    _ensure_db()
    row = get_job_row(job_id)
    if not row:
        return None
    return _job_snapshot(row)


def list_jobs(status: Optional[str] = None, limit: int = 50) -> List[Job]:
    """List recent jobs, overlaying in-memory progress/log for local active jobs."""
    _ensure_db()
    rows = list_job_rows(status=status, limit=limit)
    return [_job_snapshot(row) for row in rows]


def set_active_job_canceller(job_id: str, canceller: Any) -> None:
    """Register an in-memory canceller (must have .cancelar()) for the currently running job."""
    global _active_worker, _active_worker_job_id
    with _lock:
        _active_worker = canceller
        _active_worker_job_id = job_id


def clear_active_job_canceller(job_id: str, canceller: Any = None) -> None:
    """Unregister the in-memory canceller if it still matches job_id."""
    global _active_worker, _active_worker_job_id
    with _lock:
        if _active_worker_job_id == job_id and (canceller is None or _active_worker is canceller):
            _active_worker = None
            _active_worker_job_id = None


def signal_active_worker_cancel(job_id: str) -> bool:
    """Signal the in-memory worker to cancel if it is currently executing `job_id`."""
    with _lock:
        if _active_worker is not None and _active_worker_job_id == job_id:
            try:
                _active_worker.cancelar()
            except Exception:
                pass
            return True
    return False


def cancel_job(job_id: str, *, busy_timeout_ms: Optional[int] = None) -> bool:
    """Cancel draft/queued job immediately; request cancel if running.

    Persists cancellation in SQLite FIRST via an atomic transaction, and only
    signals the in-memory worker if it belongs to this exact job_id.
    """
    if busy_timeout_ms is not None:
        ensure_database_ready(timeout_seconds=max(0.05, busy_timeout_ms / 1000.0))
    else:
        _ensure_db()
    prev_status = cancel_job_atomic(
        job_id,
        finished_at=datetime.now(),
        queued_error_message="Cancelled while queued",
        busy_timeout_ms=busy_timeout_ms,
    )
    if prev_status is None:
        return False
    if prev_status == "running":
        signal_active_worker_cancel(job_id)
        cancel_job_interactions(job_id)
    else:
        discard_unused_partials()
    return True


def can_pause_download(job: Optional[Job]) -> bool:
    """True while this process downloads a file whose server proved to accept resuming it."""
    if job is None or job.status != "running" or job.cancel_requested_at is not None:
        return False
    if job.executor_pid != os.getpid() or not isinstance(job.progress, dict):
        return False
    download = (job.progress.get("by_stage") or {}).get("download") or {}
    return bool(download.get("pausable") and download.get("download_active"))


def pause_download(job_id: str) -> bool:
    """Ask the running download to stop, keeping the partial file (contract section 3, rule 10).

    False when it cannot be paused now. If the download ends first, the job just goes on.
    """
    if not can_pause_download(get_job(job_id)):
        return False
    with _lock:
        pause = getattr(_active_worker, "pausar", None) if _active_worker_job_id == job_id else None
        if pause is None:
            return False
        pause()
    return True


def discard_unused_partials() -> None:
    """Remove the partial files of jobs that ended or no longer exist."""
    for job_id in PausedDownload.job_ids():
        row = get_job_row(job_id)
        if not row or row[1] not in ("draft", "queued", "running"):
            PausedDownload(job_id).discard()


def _park_paused_job(job_id: str, buf: Dict[str, Any], executor_pid, executor_started_at) -> bool:
    """running -> queued + paused_at, freeing the turn. False if cancelled or lost meanwhile."""
    text, position = extend_job_log(buf.get("log_tail") or "", buf.get("log_position"), "Download pausado\n")
    conn = _connect()
    try:
        with conn:
            return conn.execute(
                """
                UPDATE jobs
                SET status = 'queued', paused_at = ?, started_at = NULL,
                    worker_id = NULL, heartbeat_at = NULL,
                    executor_pid = NULL, executor_started_at = NULL,
                    child_pid = NULL, child_started_at = NULL,
                    progress_json = ?, log_tail = ?, log_position = ?
                WHERE id = ? AND status = 'running' AND cancel_requested_at IS NULL
                  AND executor_pid = ? AND executor_started_at = ?
                """,
                (datetime.now(), buf.get("progress_json"), text, position,
                 job_id, int(executor_pid), str(executor_started_at)),
            ).rowcount == 1
    finally:
        conn.close()


def append_log(job_id: str, line: str) -> None:
    text = str(line).rstrip() + "\n"
    with _live_lock:
        buf = _live_buffers.get(job_id)
        if buf is not None:
            buf["log_tail"], buf["log_position"] = extend_job_log(
                buf["log_tail"], buf["log_position"], text
            )
            return
    _ensure_db()
    append_stored_job_log(job_id, text)


def update_progress(job_id: str, progress: Dict[str, Any]) -> None:
    """
    Merge progress by stage so polling UI does not lose earlier stage snapshots.

    Stored shape:
      {
        "by_stage": { "download": {...}, "transcription": {...}, ... },
        "last": { ... last raw event ... }
      }

    For jobs actively running in this process, updates stay in memory and are
    flushed to SQLite on the heartbeat UPDATE (every JOB_HEARTBEAT_SECONDS) and
    in the terminal state UPDATE. Calls without an active buffer write directly.
    """
    if not isinstance(progress, dict):
        return
    with _live_lock:
        buf = _live_buffers.get(job_id)
        if buf is not None:
            buf["progress"] = _merge_progress_state(buf["progress"], progress)
            return
    job = get_job(job_id)
    prev = job.progress if (job and isinstance(job.progress, dict)) else None
    state = _merge_progress_state(prev, progress)
    update_job_fields(job_id, progress_json=json.dumps(state, default=str))


def set_process_function(fn: Optional[Callable[[Job], Dict[str, Any]]]) -> None:
    """Inject process function (tests). None restores default worker bridge."""
    global _process_fn
    _process_fn = fn


def reconcile_jobs_on_startup(stale_after_seconds: int = JOB_LEASE_SECONDS) -> List[str]:
    """Fail orphan running jobs left by a previous process crash/restart or locally lost thread.

    Must run before claiming new work so a stale running row cannot block
    the queue forever.
    """
    _ensure_db()
    with _lock:
        active_ids = set(_active_local_job_ids)
    # Recovery persists its log together with failed/cancelled status, before readers stop.
    return fail_orphan_running_jobs(
        stale_after_seconds=stale_after_seconds,
        active_local_job_ids=active_ids,
        current_worker_id=_current_worker_id(),
    )


def list_stalled_jobs(stale_after_seconds: int = JOB_LEASE_SECONDS) -> List[Dict[str, Any]]:
    """Return running jobs whose executor is still alive but heartbeat expired."""
    _ensure_db()
    return list_stalled_running_jobs(stale_after_seconds=stale_after_seconds)


def terminate_stalled_job(job_id: str, *, timeout: float = 10.0) -> bool:
    """Explicit user action to force-terminate a stalled live executor and its child group."""
    _ensure_db()
    return force_terminate_stalled_job(job_id, timeout=timeout)


def start_worker_loop() -> None:
    """Ensure background loop is running (idempotent)."""
    global _worker_thread
    _ensure_db()
    with _lock:
        # Recover orphans every time we (re)start the loop process path
        if _worker_thread is None or not _worker_thread.is_alive():
            reconcile_jobs_on_startup()
            discard_unused_partials()
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        reset_child_shutdown()
        with _claim_lock:
            _stop_event.clear()
        _worker_thread = threading.Thread(
            target=_worker_loop,
            name="down-youtube-job-worker",
            daemon=True,
        )
        _worker_thread.start()


def stop_worker_loop(timeout: float = 2.0) -> None:
    """Signal loop to stop (daemon; used in tests)."""
    global _worker_thread
    with _claim_lock:
        _stop_event.set()
    t = _worker_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    with _lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = None


def request_exit_cancel(active_job_id: Optional[str] = None, *, busy_timeout_ms: int = 300) -> None:
    """Signal shutdown and cancel active work in memory BEFORE releasing pending confirmations.

    Even if SQLite is locked/busy, the in-memory worker is cancelled immediately so
    waking up a blocked confirm_callback never treats shutdown as a user 'skip'.
    """
    begin_child_shutdown()
    shutdown_interactions()
    with _claim_lock:
        _stop_event.set()

    with _lock:
        worker = _active_worker
        worker_jid = _active_worker_job_id

    if worker is not None:
        try:
            worker.cancelar()
        except Exception:
            pass

    target_ids = []
    if active_job_id:
        target_ids.append(active_job_id)
    if worker_jid and worker_jid not in target_ids:
        target_ids.append(worker_jid)

    for jid in target_ids:
        try:
            cancel_job(jid, busy_timeout_ms=busy_timeout_ms)
        except Exception:
            pass


def shutdown_worker_for_exit(active_job_id: Optional[str] = None, timeout: float = 9.0) -> bool:
    """Stop accepting new jobs, cancel active work, and terminate all child processes within one shared deadline."""
    global _worker_thread
    deadline = time.monotonic() + max(0.5, float(timeout))

    rem_ms = int(max(100, min(500, (deadline - time.monotonic()) * 1000)))
    request_exit_cancel(active_job_id, busy_timeout_ms=rem_ms)

    # Wait for worker thread to exit cleanly (leaving time for forced child cleanup if needed)
    t = _worker_thread
    if t is not None and t.is_alive():
        grace = max(0.1, min(5.0, deadline - time.monotonic() - 1.5))
        t.join(timeout=grace)

    # Force-stop any remaining tracked direct child processes within the same shared deadline
    stop_active_children(deadline=deadline)

    if t is not None and t.is_alive():
        rem = max(0.05, deadline - time.monotonic())
        t.join(timeout=rem)

    with _lock:
        if _worker_thread is not None and not _worker_thread.is_alive():
            _worker_thread = None
    return not (t is not None and t.is_alive())


def wait_job(job_id: str, timeout: Optional[float] = None, poll: float = 0.25) -> Job:
    """Block until job reaches a terminal state.

    Refuses to wait indefinitely for a `draft` job, a paused item, or an item in a paused batch.
    """
    initial = get_job(job_id)
    if not initial:
        raise KeyError(f"job not found: {job_id}")
    if initial.status == "draft":
        raise ValueError(
            f"Trabalho {job_id} está em 'draft' (rascunho) e não será iniciado automaticamente."
        )
    if initial.paused_at is not None:
        raise ValueError(
            f"Trabalho {job_id} está pausado e não pode ser aguardado até ser retomado."
        )
    if initial.batch_id:
        brow = get_batch_row(initial.batch_id)
        if brow and brow[2] == "paused":
            raise ValueError(
                f"Trabalho {job_id} pertence a um lote pausado e não pode ser aguardado até ser retomado."
            )

    start_worker_loop()
    deadline = None if timeout is None else time.time() + timeout
    terminal = {"done", "failed", "cancelled"}
    while True:
        job = get_job(job_id)
        if not job:
            raise KeyError(f"job not found: {job_id}")
        if job.status in terminal:
            return job
        if job.status == "draft":
            raise ValueError(
                f"Trabalho {job_id} voltou para 'draft' e não será iniciado automaticamente."
            )
        if job.paused_at is not None:
            raise ValueError(
                f"Trabalho {job_id} foi pausado e não pode ser aguardado."
            )
        if job.batch_id:
            brow = get_batch_row(job.batch_id)
            if brow and brow[2] == "paused":
                raise ValueError(
                    f"Trabalho {job_id} pertence a um lote pausado."
                )
        if deadline is not None and time.time() >= deadline:
            raise TimeoutError(f"job {job_id} still {job.status}")
        time.sleep(poll)


def _is_sqlite_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _retry_on_sqlite_busy(
    fn,
    *,
    max_wait_seconds: Optional[float] = 30.0,
    respect_stop: bool = False,
):
    """Retry a SQLite operation while the DB is transiently locked/busy.

    - If `max_wait_seconds` is None, retries until the lock clears or `_stop_event` is set
      (with a brief 1.0 s grace after `_stop_event` so an already-produced result is persisted
      whenever possible).
    - Never retries non-busy errors (avoiding infinite loops on schema/logic failures).
    """
    deadline = None if max_wait_seconds is None else (time.monotonic() + max(0.5, float(max_wait_seconds)))
    stop_grace_deadline = None
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_busy(exc):
                raise
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise
            if respect_stop:
                if _stop_event.is_set():
                    if stop_grace_deadline is None:
                        stop_grace_deadline = now + 1.0
                    elif now >= stop_grace_deadline:
                        raise
                    time.sleep(0.1)
                    continue
                _stop_event.wait(0.25)
            else:
                time.sleep(0.25)


def _before_worker_claim() -> None:
    """Hook point right before acquiring _claim_lock in _worker_loop (no claim decision made here)."""
    return None


def _worker_loop() -> None:
    while not _stop_event.is_set():
        # Single atomic claim in BEGIN IMMEDIATE decides exclusivity (V-11).
        # No pre-claim count_jobs_by_status query is used to decide the turn.
        _before_worker_claim()
        try:
            with _claim_lock:
                if _stop_event.is_set():
                    break
                exec_pid, exec_started = get_process_identity()
                job_id = claim_next_queued_job(
                    worker_id=_current_worker_id(),
                    supported_executors=get_registered_executors(),
                    executor_pid=exec_pid,
                    executor_started_at=exec_started,
                )
                if job_id:
                    with _lock:
                        _active_local_job_ids.add(job_id)
        except sqlite3.OperationalError as exc:
            if _is_sqlite_busy(exc):
                # Transient SQLite lock: keep the worker thread alive and retry.
                if _stop_event.wait(0.25):
                    break
                continue
            # Non-busy OperationalError: do not spin infinitely.
            break

        if not job_id:
            # Recover any dead-executor running job only when claim found nothing runnable.
            try:
                recovered = reconcile_jobs_on_startup()
            except Exception:
                recovered = []
            if recovered:
                continue
            if _stop_event.wait(0.3):
                break
            continue
        try:
            _run_one_job(job_id)
        except sqlite3.OperationalError as exc:
            if _is_sqlite_busy(exc):
                if _stop_event.wait(0.25):
                    break
                continue
            break


def _run_one_job(job_id: str) -> None:
    global _active_worker, _active_worker_job_id
    with _lock:
        _active_local_job_ids.add(job_id)
    try:
        _run_one_job_inner(job_id)
    finally:
        with _lock:
            _active_local_job_ids.discard(job_id)


def _run_one_job_inner(job_id: str) -> None:
    global _active_worker, _active_worker_job_id
    job = _retry_on_sqlite_busy(lambda: get_job(job_id), max_wait_seconds=30.0)
    # claim_next_queued_job already set status=running
    if not job or job.status not in {"running", "queued"}:
        return
    if job.status == "queued":
        # Legacy direct path: must still respect single-running and maintenance rules atomically.
        exec_pid, exec_started = get_process_identity()
        claimed = _retry_on_sqlite_busy(
            lambda: claim_specific_queued_job(
                job_id,
                worker_id=_current_worker_id(),
                supported_executors=None if _process_fn is not None else get_registered_executors(),
                executor_pid=exec_pid,
                executor_started_at=exec_started,
            ),
            max_wait_seconds=30.0,
        )
        if not claimed:
            return
        job = _retry_on_sqlite_busy(lambda: get_job(job_id), max_wait_seconds=30.0)
        if not job:
            return

    exec_pid = job.executor_pid
    exec_started = job.executor_started_at
    if exec_pid is None or not exec_started:
        exec_pid, exec_started = get_process_identity()

    _init_live_buffer(
        job_id,
        initial_progress=job.progress,
        initial_log_tail=job.log_tail,
        initial_log_position=job.log_position,
    )
    append_log(job_id, f"Job started ({job.input_type})")
    heartbeat_stop = threading.Event()
    heartbeat_stopped = False
    cancel_watch_stop = threading.Event()
    cancel_watch_stopped = False
    ownership_lost = threading.Event()

    def _on_child_register(pid: int, started_at: str) -> None:
        try:
            set_job_child_process(
                job_id,
                pid,
                started_at,
                executor_pid=exec_pid,
                executor_started_at=exec_started,
            )
        except Exception:
            pass

    def _on_child_unregister(pid: int) -> None:
        try:
            clear_job_child_process(
                job_id,
                child_pid=pid,
                executor_pid=exec_pid,
                executor_started_at=exec_started,
            )
        except Exception:
            pass

    ctx_token = set_current_job_child_context(
        job_id,
        on_register=_on_child_register,
        on_unregister=_on_child_unregister,
    )

    def _flush_heartbeat() -> bool:
        snap = _snapshot_live_buffer(job_id, include_position=True)
        if snap is None:
            return touch_job_heartbeat(
                job_id,
                _current_worker_id(),
                executor_pid=exec_pid,
                executor_started_at=exec_started,
            )
        prog_json, log_tail, log_position = snap
        return touch_job_heartbeat(
            job_id,
            _current_worker_id(),
            progress_json=prog_json,
            log_tail=log_tail,
            log_position=log_position,
            executor_pid=exec_pid,
            executor_started_at=exec_started,
        )

    def heartbeat_loop() -> None:
        while not heartbeat_stop.wait(JOB_HEARTBEAT_SECONDS):
            try:
                if not _flush_heartbeat():
                    # Either job left running or ownership was lost
                    try:
                        if not is_job_still_owned(job_id, exec_pid, exec_started):
                            ownership_lost.set()
                            signal_active_worker_cancel(job_id)
                            cancel_job_interactions(job_id)
                            stop_job_children(job_id, timeout=10.0)
                    except Exception:
                        pass
                    break
            except sqlite3.OperationalError:
                # Transient SQLite busy/locked error: keep the heartbeat thread
                # alive and retry on the next interval.
                continue

    def cancel_watcher_loop() -> None:
        """Dedicated watcher polling DB for cross-process cancel or ownership loss (<= 2 s)."""
        while not cancel_watch_stop.wait(JOB_CANCEL_POLL_SECONDS):
            try:
                cancel_req = get_job_cancel_requested(job_id)
                still_owned = is_job_still_owned(job_id, exec_pid, exec_started)
            except sqlite3.OperationalError:
                # Survive transient DB busy/lock
                continue
            except Exception:
                continue

            if not still_owned:
                ownership_lost.set()
                signal_active_worker_cancel(job_id)
                cancel_job_interactions(job_id)
                stop_job_children(job_id, timeout=10.0)
                break
            if cancel_req:
                signal_active_worker_cancel(job_id)
                cancel_job_interactions(job_id)
                stop_job_children(job_id, timeout=10.0)
                break

    try:
        _flush_heartbeat()
    except sqlite3.OperationalError as exc:
        if not _is_sqlite_busy(exc):
            raise
    heartbeat_thread = threading.Thread(
        target=heartbeat_loop,
        name=f"down-youtube-job-heartbeat-{job_id[:8]}",
        daemon=True,
    )
    heartbeat_thread.start()

    cancel_watch_thread = threading.Thread(
        target=cancel_watcher_loop,
        name=f"down-youtube-job-cancel-watch-{job_id[:8]}",
        daemon=True,
    )
    cancel_watch_thread.start()

    def _stop_watchers() -> None:
        nonlocal heartbeat_stopped, cancel_watch_stopped
        if not cancel_watch_stopped:
            cancel_watch_stop.set()
            cancel_watch_thread.join(timeout=1.0)
            cancel_watch_stopped = True
        if not heartbeat_stopped:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1.0)
            heartbeat_stopped = True

    def _final_buffer_fields() -> Dict[str, Any]:
        snap = _snapshot_live_buffer(job_id, include_position=True)
        if snap is None:
            return {}
        prog_json, log_tail, log_position = snap
        extra: Dict[str, Any] = {"log_tail": log_tail, "log_position": log_position}
        if prog_json is not None:
            extra["progress_json"] = prog_json
        return extra

    try:
        if _process_fn is not None:
            process = _process_fn
        else:
            process = REGISTERED_EXECUTORS.get(
                (str(job.kind), int(job.contract_version or 1)),
                _default_process_job,
            )
        result = process(job)
        status = result.get("status", "done") if isinstance(result, dict) else "done"
        outcome = result.get("outcome") if isinstance(result, dict) else None
        if outcome is None and status == "done":
            outcome = "converted" if job.kind == "convert" else "transcribed"
        _stop_watchers()

        if ownership_lost.is_set():
            stop_job_children(job_id, timeout=5.0)
            return

        buf_fields = _final_buffer_fields()
        if status == "paused":
            if _retry_on_sqlite_busy(
                lambda: _park_paused_job(job_id, buf_fields, exec_pid, exec_started),
                max_wait_seconds=None,
                respect_stop=True,
            ):
                return
            status = "cancelled"
        results = result.get("results") if isinstance(result, dict) else None
        _retry_on_sqlite_busy(
            lambda: finalize_job(
                job_id,
                target_status=status,
                finished_at=datetime.now(),
                error_message=result.get("error_message") if isinstance(result, dict) else None,
                cancel_error_message="Cancelled",
                expanded_count=result.get("expanded_count", 0) if isinstance(result, dict) else 0,
                progress_json=buf_fields.get("progress_json"),
                log_tail=buf_fields.get("log_tail"),
                log_position=buf_fields.get("log_position"),
                result_json=json.dumps(results, default=str) if results is not None else None,
                result_transcription_id=(
                    result.get("result_transcription_id") if isinstance(result, dict) else None
                ),
                result_video_id=(
                    result.get("result_video_id") if isinstance(result, dict) else None
                ),
                outcome=outcome,
                final_log_line=f"Job finished: {status}",
                cancel_log_line="Job cancelled",
                executor_pid=exec_pid,
                executor_started_at=exec_started,
            ),
            max_wait_seconds=None,
            respect_stop=True,
        )
    except JobOwnershipLostError:
        _stop_watchers()
        stop_job_children(job_id, timeout=5.0)
    except Exception as exc:
        _stop_watchers()
        if ownership_lost.is_set():
            stop_job_children(job_id, timeout=5.0)
            return
        buf_fields = _final_buffer_fields()
        try:
            _retry_on_sqlite_busy(
                lambda: finalize_job(
                    job_id,
                    target_status="failed",
                    finished_at=datetime.now(),
                    error_message=str(exc),
                    cancel_error_message="Cancelled",
                    progress_json=buf_fields.get("progress_json"),
                    log_tail=buf_fields.get("log_tail"),
                    log_position=buf_fields.get("log_position"),
                    final_log_line=f"Job error: {exc}",
                    cancel_log_line="Job cancelled",
                    executor_pid=exec_pid,
                    executor_started_at=exec_started,
                ),
                max_wait_seconds=None,
                respect_stop=True,
            )
        except sqlite3.OperationalError:
            pass
    finally:
        _stop_watchers()
        reset_current_job_child_context(ctx_token)
        _release_live_buffer(job_id)
        with _lock:
            if _active_worker_job_id == job_id:
                _active_worker = None
                _active_worker_job_id = None
        try:
            discard_unused_partials()
        except (OSError, sqlite3.Error):
            pass  # tried again on the next start


def _default_process_job(job: Job) -> Dict[str, Any]:
    """Run TranscriberWorker for this job (hooks optional for GUI)."""
    global _active_worker, _active_worker_job_id
    from core.worker import TranscriberWorker
    from core.url_resolver import expand_input_urls

    # Explicitly refuse unknown kind/contract_version or unknown input_type (never treat as URL)
    if job.kind != "transcribe" or not is_job_compatible(job.kind, job.contract_version):
        return {
            "status": "failed",
            "expanded_count": 0,
            "error_message": (
                f"Trabalho incompatível ou não suportado: "
                f"kind={job.kind!r}, contract_version={job.contract_version!r}"
            ),
        }
    if job.input_type not in ("url", "local", "batch"):
        return {
            "status": "failed",
            "expanded_count": 0,
            "error_message": f"Tipo de entrada desconhecido: input_type={job.input_type!r}",
        }

    with _lock:
        hooks = dict(_job_hooks.get(job.id) or {})

    confirm_cb = hooks.get("confirm")
    queue_status_cb = hooks.get("queue_status")

    def log_cb(msg):
        append_log(job.id, str(msg))

    def progress_cb(data):
        if isinstance(data, dict):
            update_progress(job.id, data)
        else:
            update_progress(job.id, {"message": str(data)})

    def complete_cb(*_args, **_kwargs):
        pass

    worker = TranscriberWorker(
        log_callback=log_cb,
        progress_callback=progress_cb,
        complete_callback=complete_cb,
        queue_status_callback=queue_status_cb,
        confirm_callback=confirm_cb,
        job_id=job.id,
        executor_pid=job.executor_pid,
        executor_started_at=job.executor_started_at,
    )
    # Freeze per-job options (v2 uses frozen snapshot; v1 / missing fields fall back to global settings)
    from core.audio import normalize_asr_preprocess_preset

    opts = job.options if isinstance(job.options, dict) else {}
    worker.job_options = dict(opts)
    worker.contract_version = int(job.contract_version or 1)
    worker.asr_audio_preprocess = normalize_asr_preprocess_preset(
        opts.get("asr_audio_preprocess")
    )
    with _lock:
        _active_worker = worker
        _active_worker_job_id = job.id

    cur_before = get_job(job.id)
    _cur_thr_fn = getattr(threading, "current_thread", None)
    _in_worker_thread = (
        callable(_cur_thr_fn)
        and _worker_thread is not None
        and _cur_thr_fn() is _worker_thread
    )
    if (_stop_event.is_set() and _in_worker_thread) or (
        cur_before and (cur_before.status == "cancelled" or cur_before.cancel_requested_at is not None)
    ):
        worker.cancelar()

    if job.input_type == "local":
        items: List[Any] = [(None, job.input_value, "local")]
        expanded_count = 1
    elif job.input_type == "batch":
        try:
            raw_items = json.loads(job.input_value)
        except Exception as exc:
            return {
                "status": "failed",
                "expanded_count": 0,
                "error_message": f"Invalid batch payload: {exc}",
            }
        # Expand any plain URL strings; keep queue tuples as worker expects
        items = []
        for it in raw_items:
            if isinstance(it, list):
                items.append(tuple(it))
            else:
                items.append(it)
        # Expand playlists inside worker via processar_lista (expand_watch_list=False)
        expanded_count = len(items)
        update_job_fields(job.id, expanded_count=expanded_count)
    else:
        expanded = expand_input_urls(
            [job.input_value],
            logger=log_cb,
            cancel_check=lambda: bool(worker.cancel_requested),
        )
        items = expanded
        expanded_count = len(expanded)
        update_job_fields(job.id, expanded_count=expanded_count)

    current = get_job(job.id)
    if current and (current.status == "cancelled" or current.cancel_requested_at is not None):
        clear_job_hooks(job.id)
        return {"status": "cancelled", "expanded_count": expanded_count}

    summary = worker.processar_lista(items)

    latest = get_job(job.id)
    if worker.cancel_requested or (
        latest and (latest.status == "cancelled" or latest.cancel_requested_at is not None)
    ):
        clear_job_hooks(job.id)
        return {
            "status": "cancelled",
            "expanded_count": expanded_count,
            "error_message": "Cancelled by user",
            "results": list(getattr(worker, "produced_results", []) or []),
        }

    if isinstance(summary, dict) and summary.get("paused"):
        return {"status": "paused", "expanded_count": expanded_count}

    failed = summary.get("failed", 0) if isinstance(summary, dict) else 0
    cancelled = summary.get("cancelled") if isinstance(summary, dict) else False
    results = []
    if isinstance(summary, dict):
        results = list(summary.get("results") or getattr(worker, "produced_results", []) or [])
    else:
        results = list(getattr(worker, "produced_results", []) or [])

    if cancelled:
        clear_job_hooks(job.id)
        return {
            "status": "cancelled",
            "expanded_count": expanded_count,
            "error_message": "Cancelled",
            "results": results,
        }
    if failed and (
        not isinstance(summary, dict)
        or summary.get("sucesso", summary.get("success", 0)) == 0
    ):
        err = worker.last_error or "Processing failed"
        clear_job_hooks(job.id)
        return {
            "status": "failed",
            "expanded_count": expanded_count,
            "error_message": err,
            "results": results,
        }

    # Persist ordered results produced by the worker — never re-lookup by original URL
    result_tid = None
    result_vid = None
    if len(results) == 1:
        result_tid = results[0].get("transcription_id")
        result_vid = results[0].get("video_id")

    skipped_count = summary.get("skipped", 0) if isinstance(summary, dict) else 0
    success_count = (
        summary.get("sucesso", summary.get("success", 0)) if isinstance(summary, dict) else 0
    )
    summary_outcome = summary.get("outcome") if isinstance(summary, dict) else None
    if skipped_count > 0 and success_count == 0 and failed == 0:
        outcome = "skipped_no_caption" if summary_outcome == "skipped_no_caption" else "skipped_duplicate"
    elif summary_outcome == "caption" and success_count > 0 and failed == 0:
        outcome = "caption"
    else:
        outcome = "transcribed"

    clear_job_hooks(job.id)
    return {
        "status": "done",
        "outcome": outcome,
        "expanded_count": expanded_count,
        "results": results,
        "result_transcription_id": result_tid,
        "result_video_id": result_vid,
    }


def _process_convert_job(job: Job) -> Dict[str, Any]:
    """Dispatch ('convert', 2) jobs to app.conversion without touching TranscriberWorker."""
    from app.conversion import execute_conversion_job

    return execute_conversion_job(job)


# Register the actually implemented executors (contract section 2, item 5).
REGISTERED_EXECUTORS[("transcribe", 1)] = _default_process_job
REGISTERED_EXECUTORS[("transcribe", 2)] = _default_process_job
REGISTERED_EXECUTORS[("convert", 2)] = _process_convert_job

