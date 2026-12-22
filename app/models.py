"""Domain models for the application layer."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.job_options import sanitize_options_for_display


JOB_STATUSES = frozenset({"draft", "queued", "running", "done", "failed", "cancelled"})
BATCH_STATES = frozenset({"active", "paused", "cancelled"})


@dataclass
class Batch:
    id: str
    title: Optional[str] = None
    state: str = "active"  # active | paused | cancelled
    created_at: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        val = data.get("created_at")
        if isinstance(val, datetime):
            data["created_at"] = val.isoformat()
        return data


@dataclass
class Job:
    id: str
    status: str
    input_type: str  # url | local | batch
    input_value: str
    expanded_count: int = 0
    progress: Optional[Dict[str, Any]] = None
    log_tail: str = ""
    error_message: Optional[str] = None
    result_transcription_id: Optional[int] = None
    result_video_id: Optional[int] = None
    results: Optional[List[Dict[str, Any]]] = None
    created_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    options: Optional[Dict[str, Any]] = None
    kind: str = "transcribe"
    contract_version: int = 1
    executor_pid: Optional[int] = None
    executor_started_at: Optional[str] = None
    cancel_requested_at: Optional[datetime] = None
    compatibility_notice: Optional[str] = None
    batch_id: Optional[str] = None
    position: Optional[int] = None
    attempt: int = 1
    outcome: Optional[str] = None
    paused_at: Optional[datetime] = None
    legacy_queue_id: Optional[int] = None
    child_pid: Optional[int] = None
    child_started_at: Optional[str] = None

    # Internal snapshot metadata, intentionally absent from CLI/API responses.
    log_position: Optional[int] = None
    log_pending: bool = False

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data.pop("log_position")
        data.pop("log_pending")
        if isinstance(data.get("options"), dict):
            data["options"] = sanitize_options_for_display(data["options"])
        for key in ("created_at", "started_at", "finished_at", "cancel_requested_at", "paused_at"):
            val = data.get(key)
            if isinstance(val, datetime):
                data[key] = val.isoformat()
        return data


def batch_from_row(row) -> Batch:
    return Batch(
        id=row[0],
        title=row[1],
        state=row[2] or "active",
        created_at=row[3] if len(row) > 3 else None,
    )


def job_from_row(row) -> Job:
    """Map database row (tuple) to Job.

    Columns:
      0 id, 1 status, 2 input_type, 3 input_value, 4 expanded_count,
      5 progress_json, 6 log_tail, 7 error_message,
      8 result_transcription_id, 9 result_video_id,
      10 created_at, 11 started_at, 12 finished_at, 13 result_json (optional),
      14 worker_id, 15 heartbeat_at, 16 options_json (optional),
      17 log_position (optional),
      18 kind, 19 contract_version, 20 executor_pid, 21 executor_started_at,
      22 cancel_requested_at,
      23 batch_id, 24 position, 25 attempt, 26 outcome, 27 paused_at,
      28 legacy_queue_id
    """
    import json

    progress = None
    if row[5]:
        try:
            progress = json.loads(row[5])
        except Exception:
            progress = {"raw": row[5]}

    results = None
    if len(row) > 13 and row[13]:
        try:
            parsed = json.loads(row[13])
            if isinstance(parsed, list):
                results = parsed
        except Exception:
            results = None

    options = None
    if len(row) > 16 and row[16]:
        try:
            parsed_opts = json.loads(row[16])
            if isinstance(parsed_opts, dict):
                options = parsed_opts
        except Exception:
            options = None
    # Legacy jobs without options_json → treat as off (snapshot migration)
    if options is None:
        options = {"asr_audio_preprocess": "off"}

    return Job(
        id=row[0],
        status=row[1],
        input_type=row[2],
        input_value=row[3],
        expanded_count=row[4] or 0,
        progress=progress,
        log_tail=row[6] or "",
        log_position=row[17] if len(row) > 17 else None,
        error_message=row[7],
        result_transcription_id=row[8],
        result_video_id=row[9],
        results=results,
        created_at=row[10],
        started_at=row[11],
        finished_at=row[12],
        options=options,
        kind=(row[18] if len(row) > 18 and row[18] else "transcribe"),
        contract_version=(int(row[19]) if len(row) > 19 and row[19] is not None else 1),
        executor_pid=(row[20] if len(row) > 20 else None),
        executor_started_at=(row[21] if len(row) > 21 else None),
        cancel_requested_at=(row[22] if len(row) > 22 else None),
        batch_id=(row[23] if len(row) > 23 else None),
        position=(int(row[24]) if len(row) > 24 and row[24] is not None else None),
        attempt=(int(row[25]) if len(row) > 25 and row[25] is not None else 1),
        outcome=(row[26] if len(row) > 26 else None),
        paused_at=(row[27] if len(row) > 27 else None),
        legacy_queue_id=(int(row[28]) if len(row) > 28 and row[28] is not None else None),
        child_pid=(int(row[29]) if len(row) > 29 and row[29] is not None else None),
        child_started_at=(row[30] if len(row) > 30 else None),
    )
