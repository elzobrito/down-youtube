"""Toolkit-agnostic History service (contract §9, V-10).

Never imports tkinter or PySide6.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from database import (
    _connect,
    add_history,
    clear_history,
    ensure_database_ready,
    from_storage_path,
)


def _decode_details(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"raw": parsed}
    except (TypeError, ValueError):
        return {}


def _row_to_history_item(row: sqlite3.Row) -> Dict[str, Any]:
    input_path = from_storage_path(row["input_path"]) if row["input_path"] else None
    audio_path = from_storage_path(row["audio_path"]) if row["audio_path"] else None
    video_path = from_storage_path(row["video_path"]) if row["video_path"] else None
    output_file = row["output_file"]
    title = row["video_title"]
    if not title and input_path:
        title = Path(input_path).name
    elif not title and output_file:
        title = Path(str(output_file)).name

    return {
        "id": int(row["id"]),
        "video_id": int(row["video_id"]) if row["video_id"] is not None else None,
        "operation": row["operation"] or "transcribe",
        "job_id": row["job_id"],
        "url": row["video_url"],
        "title": title,
        "status": row["status"],
        "error_message": row["error_message"],
        "input_path": input_path,
        "output_file": output_file,
        "audio_path": audio_path,
        "video_path": video_path,
        "processing_time_seconds": row["processing_time_seconds"],
        "details": _decode_details(row["details_json"]),
        "created_at": str(row["created_at"]) if row["created_at"] is not None else None,
    }


def list_history(
    *,
    operation: Optional[str] = None,
    status: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """Paginated SQL query over history with total count and operation/status filters (V-10)."""
    ensure_database_ready()
    eff_limit = max(1, int(limit))
    eff_offset = max(0, int(offset))

    where_clauses: List[str] = []
    params: List[Any] = []

    if operation and str(operation).strip().lower() not in ("all", "todos", "*"):
        where_clauses.append("COALESCE(h.operation, 'transcribe') = ?")
        params.append(str(operation).strip().lower())

    if status and str(status).strip().lower() not in ("all", "todos", "*"):
        where_clauses.append("h.status = ?")
        params.append(str(status).strip())

    clean_q = (query or "").strip()
    if clean_q:
        like_pat = f"%{clean_q}%"
        where_clauses.append(
            "("
            "COALESCE(v.title, '') LIKE ? "
            "OR COALESCE(v.url, '') LIKE ? "
            "OR COALESCE(h.input_path, '') LIKE ? "
            "OR COALESCE(h.output_file, '') LIKE ? "
            "OR COALESCE(h.error_message, '') LIKE ?"
            ")"
        )
        params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    base_from = f"FROM history h LEFT JOIN videos v ON h.video_id = v.id {where_sql}"

    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        total = int(conn.execute(f"SELECT COUNT(*) {base_from}", tuple(params)).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT
                h.id AS id,
                h.video_id AS video_id,
                COALESCE(h.operation, 'transcribe') AS operation,
                h.job_id AS job_id,
                h.status AS status,
                h.error_message AS error_message,
                h.output_file AS output_file,
                h.audio_path AS audio_path,
                h.video_path AS video_path,
                h.input_path AS input_path,
                h.processing_time_seconds AS processing_time_seconds,
                h.details_json AS details_json,
                h.created_at AS created_at,
                v.url AS video_url,
                v.title AS video_title
            {base_from}
            ORDER BY h.created_at DESC, h.id DESC
            LIMIT ? OFFSET ?
            """,
            tuple(params) + (eff_limit, eff_offset),
        ).fetchall()
    finally:
        conn.close()

    return {
        "items": [_row_to_history_item(r) for r in rows],
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
    }


def get_history_entry(history_id: int) -> Optional[Dict[str, Any]]:
    ensure_database_ready()
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT
                h.id AS id,
                h.video_id AS video_id,
                COALESCE(h.operation, 'transcribe') AS operation,
                h.job_id AS job_id,
                h.status AS status,
                h.error_message AS error_message,
                h.output_file AS output_file,
                h.audio_path AS audio_path,
                h.video_path AS video_path,
                h.input_path AS input_path,
                h.processing_time_seconds AS processing_time_seconds,
                h.details_json AS details_json,
                h.created_at AS created_at,
                v.url AS video_url,
                v.title AS video_title
            FROM history h
            LEFT JOIN videos v ON h.video_id = v.id
            WHERE h.id = ?
            """,
            (int(history_id),),
        ).fetchone()
    finally:
        conn.close()
    return _row_to_history_item(row) if row is not None else None


def record_conversion_history(
    *,
    input_path: str,
    status: str = "sucesso",
    output_file: Optional[str] = None,
    error_message: Optional[str] = None,
    job_id: Optional[str] = None,
    processing_time_seconds: Optional[float] = None,
    details: Optional[Dict[str, Any]] = None,
) -> int:
    """Record a media conversion history entry without creating videos/transcriptions or touching RAG."""
    ensure_database_ready()
    return int(
        add_history(
            None,
            status,
            error_message=error_message,
            output_file=output_file,
            processing_time_seconds=processing_time_seconds,
            operation="convert",
            job_id=job_id,
            input_path=str(input_path),
            details_json=details,
        )
    )


def clear_history_records() -> None:
    """Delete ONLY history rows; NEVER deletes any media files on disk (contract §9.3)."""
    ensure_database_ready()
    clear_history()


def build_reprocess_request(history_id: int) -> Dict[str, Any]:
    """Determine how to reprocess a history item (contract §9.4).

    - Link transcription -> uses URL.
    - Local transcription -> uses input_path (or local v.url) if file exists.
    - Conversion -> uses input_path with same profile and new output name (on_collision='rename').
    - Missing link & missing/nonexistent file -> {'available': False, 'status': 'indisponível', 'reason': ...}.
    """
    entry = get_history_entry(int(history_id))
    if entry is None:
        return {
            "available": False,
            "status": "indisponível",
            "reason": f"Registro de histórico {history_id} não encontrado.",
        }

    op = entry["operation"]
    url = (entry.get("url") or "").strip()
    input_path = (entry.get("input_path") or "").strip()

    if op == "convert":
        if not input_path:
            return {
                "available": False,
                "status": "indisponível",
                "reason": "Arquivo de origem da conversão não está registrado.",
            }
        if not Path(input_path).exists():
            return {
                "available": False,
                "status": "indisponível",
                "reason": f"Arquivo de origem não encontrado: {input_path}",
            }
        details = entry.get("details") or {}
        return {
            "available": True,
            "status": "disponível",
            "operation": "convert",
            "input_type": "local",
            "input_path": input_path,
            "profile": details.get("profile"),
            "on_collision": "rename",
        }

    # Transcription
    if url.startswith("http://") or url.startswith("https://"):
        return {
            "available": True,
            "status": "disponível",
            "operation": "transcribe",
            "input_type": "url",
            "url": url,
        }

    local_candidate = input_path or url
    if local_candidate and Path(local_candidate).exists():
        return {
            "available": True,
            "status": "disponível",
            "operation": "transcribe",
            "input_type": "local",
            "input_path": local_candidate,
        }

    return {
        "available": False,
        "status": "indisponível",
        "reason": "Nem link remoto nem arquivo local de origem estão disponíveis para reprocessar.",
    }
