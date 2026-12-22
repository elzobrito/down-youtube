"""Framework-agnostic Queue and Batch service (contract section 3)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.job_options import (
    JobOptionsError,
    snapshot_global_options,
    stat_model_file,
    validate_transcribe_options,
)
from app.jobs import (
    cancel_job,
    discard_unused_partials,
    get_job,
    set_job_hooks,
    signal_active_worker_cancel,
    start_worker_loop,
)
from app.models import Batch, Job, batch_from_row, job_from_row
from database import (
    JobNotEditableError,
    _connect,
    cancel_batch_atomic,
    cancel_gui_batch_atomic,
    clear_queue_jobs_atomic,
    count_clearable_queue_jobs,
    ensure_database_ready,
    find_active_batch_id as _db_find_active_batch_id,
    get_batch_row,
    insert_queue_jobs_bulk,
    list_batch_in_flight_ids,
    list_batch_job_rows,
    list_batch_rows,
    list_gui_queue_job_rows,
    list_queue_job_rows,
    promote_drafts_to_batch,
    remove_queue_job_atomic,
    reorder_job_atomic,
    reorder_jobs_list_atomic,
    replace_job_with_expanded_items,
    reprocess_job_atomic,
    revert_batch_on_exit_atomic,
    revert_cancelled_job_to_draft_atomic,
    set_batch_state_atomic,
    set_job_paused_atomic,
    update_job_options_atomic,
)


def _infer_input_type(value: str, explicit: Optional[str] = None) -> str:
    if explicit in ("url", "local"):
        return explicit
    low = str(value or "").strip().lower()
    if low.startswith("http://") or low.startswith("https://"):
        return "url"
    return "local"


def add_item(
    value: str,
    *,
    input_type: Optional[str] = None,
    options: Optional[Dict[str, Any]] = None,
    status: str = "draft",
    batch_id: Optional[str] = None,
    batch_title: Optional[str] = None,
    job_id: Optional[str] = None,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    auto_start: bool = False,
) -> str:
    """Add a single item to the queue, freezing effective v2 options at enqueue time."""
    if status not in ("draft", "queued"):
        raise ValueError(f"Invalid initial queue status: {status!r}")
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("value is empty")

    ensure_database_ready()
    frozen = snapshot_global_options(overrides=options)
    jid = job_id or str(uuid.uuid4())
    if confirm_callback is not None:
        set_job_hooks(jid, confirm_callback=confirm_callback)

    ids = insert_queue_jobs_bulk(
        [
            {
                "id": jid,
                "input_type": _infer_input_type(raw, input_type),
                "input_value": raw,
                "options_json": json.dumps(frozen),
                "kind": "transcribe",
                "contract_version": 2,
            }
        ],
        status=status,
        batch_id=batch_id,
        batch_title=batch_title,
    )
    if auto_start and status == "queued":
        start_worker_loop()
    return ids[0]


def add_items(
    values: Sequence[Any],
    *,
    options: Optional[Dict[str, Any]] = None,
    status: str = "draft",
    batch_id: Optional[str] = None,
    batch_title: Optional[str] = None,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    auto_start: bool = False,
) -> List[str]:
    """Add multiple items in one atomic transaction with sequential positions and frozen v2 options.

    Each entry in `values` may be a string or a (value, input_type) tuple.
    """
    if status not in ("draft", "queued"):
        raise ValueError(f"Invalid initial queue status: {status!r}")
    ensure_database_ready()
    frozen = snapshot_global_options(overrides=options)
    opts_json = json.dumps(frozen)

    payload = []
    for entry in values or []:
        if isinstance(entry, (tuple, list)) and len(entry) >= 2:
            raw = str(entry[0] or "").strip()
            explicit = str(entry[1]).strip() if entry[1] else None
        else:
            raw = str(entry or "").strip()
            explicit = None
        if not raw:
            continue
        jid = str(uuid.uuid4())
        if confirm_callback is not None:
            set_job_hooks(jid, confirm_callback=confirm_callback)
        payload.append(
            {
                "id": jid,
                "input_type": _infer_input_type(raw, explicit),
                "input_value": raw,
                "options_json": opts_json,
                "kind": "transcribe",
                "contract_version": 2,
            }
        )

    if not payload:
        return []

    created = insert_queue_jobs_bulk(
        payload,
        status=status,
        batch_id=batch_id,
        batch_title=batch_title,
    )
    if auto_start and status == "queued":
        start_worker_loop()
    return created


def list_items(
    *,
    statuses: Optional[Sequence[str]] = None,
    batch_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    include_standalone_queued: bool = False,
) -> List[Job]:
    """List queue items in execution order (position ASC, created_at ASC) with pagination."""
    ensure_database_ready()
    rows = list_queue_job_rows(
        statuses=statuses,
        batch_id=batch_id,
        limit=limit,
        offset=offset,
        include_standalone_queued=include_standalone_queued,
    )
    return [job_from_row(r) for r in rows]


def list_gui_queue_items(*, limit: int = 100000, offset: int = 0) -> List[Job]:
    """List items displayed in the GUI Queue tab (draft, queue-queued/running, and queue-failed)."""
    ensure_database_ready()
    return [job_from_row(r) for r in list_gui_queue_job_rows(limit=limit, offset=offset)]


@dataclass(frozen=True)
class QueueRow:
    """What a queue screen shows. Light on purpose: a full Job carries options and log."""

    id: str
    status: str
    kind: str
    input_type: str
    value: str
    created_at: Optional[str]
    attempt: int
    error: Optional[str]
    paused: bool  # this item
    held: bool  # its batch
    cancelling: bool


def queue_view() -> List[QueueRow]:
    """The items of list_gui_queue_items, in execution order, read in a single query."""
    ensure_database_ready()
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT j.id, j.status, j.kind, j.input_type, j.input_value, CAST(j.created_at AS TEXT),
                   COALESCE(j.attempt, 1), j.error_message, j.paused_at IS NOT NULL,
                   COALESCE(b.state = 'paused', 0), j.cancel_requested_at IS NOT NULL
            FROM jobs j LEFT JOIN batches b ON b.id = j.batch_id
            WHERE j.input_type != 'batch'
              AND (j.status = 'draft'
                   OR (j.status IN ('queued', 'running', 'failed')
                       AND (j.batch_id IS NOT NULL OR j.legacy_queue_id IS NOT NULL)))
            ORDER BY j.position IS NULL, j.position, j.created_at, j.rowid
            """
        ).fetchall()
    finally:
        conn.close()
    return [QueueRow(*r[:8], *map(bool, r[8:])) for r in rows]


def remove_items(job_ids: Sequence[str]) -> int:
    """Remove several items at once. Running and finished ones are kept."""
    ensure_database_ready()
    ids = [(str(i),) for i in job_ids]
    conn = _connect()
    try:
        with conn:
            removed = conn.executemany(
                "DELETE FROM jobs WHERE id = ? AND status IN ('draft', 'queued', 'failed')", ids
            ).rowcount
    finally:
        conn.close()
    discard_unused_partials()
    return removed


def _set_waiting_batches(current: str, new: str) -> int:
    ensure_database_ready()
    conn = _connect()
    try:
        with conn:
            return conn.execute(
                """
                UPDATE batches SET state = ?
                WHERE state = ? AND id IN (SELECT batch_id FROM jobs WHERE status = 'queued')
                """,
                (new, current),
            ).rowcount
    finally:
        conn.close()


def pause_queue() -> int:
    """Hold every batch with waiting items. The running one finishes; CLI and API jobs go on."""
    return _set_waiting_batches("active", "paused")


def resume_queue(*, auto_start: bool = True) -> int:
    changed = _set_waiting_batches("paused", "active")
    if changed and auto_start:
        start_worker_loop()
    return changed


def count_clearable() -> int:
    ensure_database_ready()
    return count_clearable_queue_jobs()


def remove_item(job_id: str) -> bool:
    ensure_database_ready()
    removed = remove_queue_job_atomic(str(job_id))
    discard_unused_partials()
    return removed


def clear_queue() -> int:
    """Remove draft, queued-in-queue, and paused items.

    Never removes running jobs, finished history, or standalone CLI/API queued jobs.
    """
    ensure_database_ready()
    removed = clear_queue_jobs_atomic()
    discard_unused_partials()
    return removed


def reorder_item(job_id: str, new_position: int) -> None:
    ensure_database_ready()
    reorder_job_atomic(str(job_id), int(new_position))


def reorder_items(ordered_job_ids: Sequence[str]) -> None:
    ensure_database_ready()
    reorder_jobs_list_atomic([str(i) for i in ordered_job_ids])


def edit_options(job_id: str, overrides: Dict[str, Any]) -> Dict[str, Any]:
    """Explicitly edit options of a draft or queued job.

    Validates overrides strictly and verifies the job is still draft/queued inside BEGIN IMMEDIATE.
    """
    ensure_database_ready()
    validated_overrides = validate_transcribe_options(overrides)
    existing = get_job(str(job_id))
    if not existing:
        raise KeyError(f"job not found: {job_id}")
    if existing.status not in ("draft", "queued"):
        raise JobNotEditableError(
            f"Não é possível editar opções de trabalho no estado '{existing.status}'."
        )

    if existing.contract_version >= 2 and isinstance(existing.options, dict):
        merged = dict(existing.options)
        merged.update(validated_overrides)
        if "model_path" in validated_overrides and "model_size" not in validated_overrides:
            ms, mm = stat_model_file(merged.get("model_path"))
            merged["model_size"] = ms
            merged["model_mtime"] = mm
        if merged.get("cookie_source") == "none":
            merged["cookie_path"] = None
        final_opts = validate_transcribe_options(merged)
    else:
        final_opts = snapshot_global_options(overrides=validated_overrides)

    update_job_options_atomic(str(job_id), json.dumps(final_opts), contract_version=2)
    return final_opts


def process_queue(
    job_ids: Optional[Sequence[str]] = None,
    *,
    title: Optional[str] = None,
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    auto_start: bool = True,
    include_failed: bool = False,
) -> Tuple[Optional[str], List[str]]:
    """Promote draft items (and optionally failed GUI-queue items via in-place reprocess)
    to queued in a new batch in one atomic transaction.

    Registers confirm_callback BEFORE promoting so the already-running worker loop
    cannot claim an item before its confirmation handler is attached.
    """
    ensure_database_ready()
    # Identify target ids first so we can register confirm_callback before promotion
    if job_ids is not None:
        candidate_ids = [str(i) for i in job_ids]
    elif include_failed:
        gui_rows = list_gui_queue_job_rows(limit=100000, offset=0)
        candidate_ids = [r[0] for r in gui_rows if r[1] in ("draft", "failed")]
    else:
        draft_rows = list_queue_job_rows(statuses=["draft"], limit=100000, offset=0)
        candidate_ids = [r[0] for r in draft_rows]

    if confirm_callback is not None:
        for jid in candidate_ids:
            set_job_hooks(jid, confirm_callback=confirm_callback)

    batch_id, promoted = promote_drafts_to_batch(
        job_ids=candidate_ids if job_ids is not None else None,
        title=title,
        include_failed_queue=include_failed,
    )
    if batch_id and promoted and auto_start:
        start_worker_loop()
    return batch_id, promoted


def pause_batch(batch_id: str) -> bool:
    """Pause a batch. Any currently running item finishes; subsequent items wait."""
    ensure_database_ready()
    return set_batch_state_atomic(str(batch_id), "paused")


def resume_batch(batch_id: str, *, auto_start: bool = True) -> bool:
    ensure_database_ready()
    ok = set_batch_state_atomic(str(batch_id), "active")
    if ok and auto_start:
        start_worker_loop()
    return ok


def pause_item(job_id: str) -> bool:
    ensure_database_ready()
    return set_job_paused_atomic(str(job_id), True)


def resume_item(job_id: str, *, auto_start: bool = True) -> bool:
    ensure_database_ready()
    ok = set_job_paused_atomic(str(job_id), False)
    if ok and auto_start:
        start_worker_loop()
    return ok


def cancel_batch(
    batch_id: str,
    *,
    busy_timeout_ms: Optional[int] = None,
) -> Tuple[List[str], Optional[str]]:
    """Cancel a batch: mark batches.state='cancelled', cancel draft/queued items,
    and request cancellation on the running item (both in DB and in memory)."""
    if busy_timeout_ms is not None:
        ensure_database_ready(timeout_seconds=max(0.05, busy_timeout_ms / 1000.0))
    else:
        ensure_database_ready()
    cancelled_ids, running_id = cancel_batch_atomic(
        str(batch_id),
        busy_timeout_ms=busy_timeout_ms,
    )
    if running_id:
        signal_active_worker_cancel(running_id)
    discard_unused_partials()
    return cancelled_ids, running_id


def reprocess_item(
    job_id: str,
    *,
    options: Optional[Dict[str, Any]] = None,
    use_current_settings: bool = False,
    target_status: str = "queued",
    confirm_callback: Optional[Callable[[str, str], bool]] = None,
    auto_start: bool = True,
) -> int:
    """Reprocess a terminal job in place, preserving legacy_queue_id and history."""
    ensure_database_ready()
    opts_json = None
    cv = None
    if use_current_settings or options is not None:
        frozen = snapshot_global_options(overrides=options)
        opts_json = json.dumps(frozen)
        cv = 2

    if confirm_callback is not None:
        set_job_hooks(str(job_id), confirm_callback=confirm_callback)

    attempt = reprocess_job_atomic(
        str(job_id),
        target_status=target_status,
        options_json=opts_json,
        contract_version=cv,
    )
    if auto_start and target_status == "queued":
        start_worker_loop()
    return attempt


def replace_expanded_item(job_id: str, expanded_values: Sequence[str]) -> List[str]:
    ensure_database_ready()
    return replace_job_with_expanded_items(str(job_id), list(expanded_values))


def cancel_gui_batch(
    batch_id: str,
    *,
    busy_timeout_ms: Optional[int] = None,
) -> Tuple[List[str], Optional[str]]:
    """GUI cancel button: revert unstarted queued items to draft so they remain visible and
    reprocessable without incrementing attempt, and request cancellation on any running item."""
    if busy_timeout_ms is not None:
        ensure_database_ready(timeout_seconds=max(0.05, busy_timeout_ms / 1000.0))
    else:
        ensure_database_ready()
    reverted_ids, running_id = cancel_gui_batch_atomic(
        str(batch_id),
        busy_timeout_ms=busy_timeout_ms,
    )
    if running_id:
        signal_active_worker_cancel(running_id)
    return reverted_ids, running_id


def revert_cancelled_job_to_draft(job_id: str, *, busy_timeout_ms: int = 500) -> bool:
    return revert_cancelled_job_to_draft_atomic(str(job_id), busy_timeout_ms=busy_timeout_ms)


def get_batch_in_flight_ids(batch_id: str, *, busy_timeout_ms: int = 300) -> List[str]:
    return list_batch_in_flight_ids(str(batch_id), busy_timeout_ms=busy_timeout_ms)


def revert_batch_to_draft(
    batch_id: str,
    *,
    interrupted_job_id: Optional[str] = None,
    interrupted_job_ids: Optional[Sequence[str]] = None,
    busy_timeout_ms: int = 500,
) -> None:
    revert_batch_on_exit_atomic(
        str(batch_id),
        interrupted_job_id=interrupted_job_id,
        interrupted_job_ids=interrupted_job_ids,
        busy_timeout_ms=busy_timeout_ms,
    )


def get_batch(batch_id: str) -> Optional[Batch]:
    ensure_database_ready()
    row = get_batch_row(str(batch_id))
    return batch_from_row(row) if row else None


def list_batches(*, state: Optional[str] = None, limit: int = 50) -> List[Batch]:
    ensure_database_ready()
    return [batch_from_row(r) for r in list_batch_rows(state=state, limit=limit)]


def list_batch_items(batch_id: str) -> List[Job]:
    ensure_database_ready()
    return [job_from_row(r) for r in list_batch_job_rows(str(batch_id))]


def find_active_batch_id() -> Optional[str]:
    ensure_database_ready()
    return _db_find_active_batch_id()


__all__ = [
    "JobNotEditableError",
    "JobOptionsError",
    "QueueRow",
    "add_item",
    "add_items",
    "cancel_batch",
    "clear_queue",
    "count_clearable",
    "edit_options",
    "find_active_batch_id",
    "get_batch",
    "list_batch_items",
    "list_batches",
    "list_items",
    "pause_batch",
    "pause_item",
    "pause_queue",
    "process_queue",
    "queue_view",
    "remove_item",
    "remove_items",
    "reorder_item",
    "reorder_items",
    "replace_expanded_item",
    "reprocess_item",
    "resume_batch",
    "resume_item",
    "resume_queue",
    "revert_batch_to_draft",
]
