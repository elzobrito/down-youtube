"""Toolkit-agnostic Media Files service (contract §10.7 & §2.3–2.4).

Never imports tkinter or PySide6.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, urlparse

from config import Config, assert_write_allowed
from core.url_resolver import canonicalize_watch_url, is_http_url
from database import (
    _connect,
    ensure_database_ready,
    from_storage_path,
    get_setting,
    normalize_source_site,
)


class InvalidMediaTargetError(ValueError):
    """Raised when the target path is not a registered media file or is a protected internal file."""


class MediaConfirmationRequiredError(ValueError):
    """Raised when deleting media used by transcriptions without explicit confirmation of the list."""

    def __init__(self, message: str, *, transcriptions: List[Dict[str, Any]]) -> None:
        super().__init__(message)
        self.transcriptions = transcriptions


class MediaInUseByJobError(RuntimeError):
    """Raised when attempting to delete media referenced by a queued or running job."""

    def __init__(self, message: str, *, job_ids: List[str]) -> None:
        super().__init__(message)
        self.job_ids = job_ids


def _same_path(a: Optional[str], target_resolved: Path) -> bool:
    if not a:
        return False
    try:
        return Path(a).expanduser().resolve() == target_resolved
    except OSError:
        return str(a) == str(target_resolved)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _protected_internal_reason(raw_path: Path, resolved_path: Path) -> Optional[str]:
    """Return a non-empty reason if raw_path or resolved_path is a directory or protected internal file."""
    if raw_path.exists() and raw_path.is_dir():
        return "diretório não pode ser apagado como mídia"
    if resolved_path.exists() and resolved_path.is_dir():
        return "diretório não pode ser apagado como mídia"

    cfg = Config()
    data_dir = Path(cfg.data_dir).expanduser().resolve()
    db_path = Path(cfg.db_path).expanduser().resolve()

    protected_exact: Set[Path] = {
        db_path,
        Path(str(db_path) + "-wal"),
        Path(str(db_path) + "-shm"),
        Path(str(db_path) + "-journal"),
        (data_dir / "youtube_rag.sqlite").resolve(),
        Path(str((data_dir / "youtube_rag.sqlite").resolve()) + "-wal"),
        Path(str((data_dir / "youtube_rag.sqlite").resolve()) + "-shm"),
        Path(str((data_dir / "youtube_rag.sqlite").resolve()) + "-journal"),
        (data_dir / "config.json").resolve(),
        (data_dir / "portable.flag").resolve(),
        (data_dir / "rag_manifest.jsonl").resolve(),
        (data_dir / "rag_index_queue.jsonl").resolve(),
        (data_dir / "rag_writer.lock").resolve(),
        (data_dir / "rag_backfill_report.json").resolve(),
    }

    protected_dirs: Tuple[Path, ...] = (
        (data_dir / "backups").resolve(),
        (data_dir / "rag_corpus").resolve(),
        (data_dir / "logs").resolve(),
    )

    protected_suffixes = (
        ".db",
        ".sqlite",
        ".sqlite3",
        "-wal",
        "-shm",
        "-journal",
        ".lock",
        ".log",
        ".jsonl",
    )

    for cand in (raw_path, resolved_path):
        try:
            cand_norm = cand.resolve()
        except OSError:
            cand_norm = cand
        name_low = cand.name.lower()
        norm_name_low = cand_norm.name.lower()

        if cand_norm in protected_exact:
            return f"arquivo interno protegido ({cand_norm.name})"

        if ".restore-tmp-" in norm_name_low or ".corrupt-" in norm_name_low:
            return f"arquivo temporário/backup interno protegido ({cand_norm.name})"

        for pdir in protected_dirs:
            if cand_norm == pdir or _is_within(cand_norm, pdir):
                return f"arquivo em diretório interno protegido ({pdir.name})"

        if any(name_low.endswith(suf) or norm_name_low.endswith(suf) for suf in protected_suffixes):
            return f"tipo de arquivo interno protegido ({cand_norm.name})"

        # Config/settings json directly in data_dir
        if cand_norm.parent == data_dir and norm_name_low.endswith(".json"):
            return f"arquivo de configuração/estado interno protegido ({cand_norm.name})"

    # Also check custom rag_db_name configured in settings (if any)
    try:
        rag_db_name = (get_setting("rag_db_name") or "").strip()
    except Exception:
        rag_db_name = ""
    if rag_db_name:
        custom_rag = (data_dir / rag_db_name).resolve()
        custom_set = {
            custom_rag,
            Path(str(custom_rag) + "-wal"),
            Path(str(custom_rag) + "-shm"),
            Path(str(custom_rag) + "-journal"),
        }
        for cand in (raw_path, resolved_path):
            try:
                cand_norm = cand.resolve()
            except OSError:
                cand_norm = cand
            if cand_norm in custom_set:
                return f"base da memória protegida ({cand_norm.name})"

    return None


def _extract_yt_video_id_from_url(url: str) -> Optional[str]:
    if not url or not is_http_url(url):
        return None
    try:
        canon = canonicalize_watch_url(url)
        parsed = urlparse(canon)
        v_list = parse_qs(parsed.query).get("v")
        if v_list and v_list[0]:
            return v_list[0].strip()
    except Exception:
        return None
    return None


def _url_keys(url: Optional[str], *, video_id: Optional[str] = None, source_site: Optional[str] = None) -> Tuple[Set[str], Set[Tuple[str, str]]]:
    """Return (canonical_url_keys, (site, video_id)_keys) for matching equivalent URLs."""
    urls: Set[str] = set()
    site_vids: Set[Tuple[str, str]] = set()
    raw = (url or "").strip()
    site = normalize_source_site(source_site=source_site, url=raw or None) if (source_site or raw) else ""
    if raw:
        urls.add(raw)
        if is_http_url(raw):
            try:
                canon = canonicalize_watch_url(raw)
                if canon:
                    urls.add(canon)
            except Exception:
                pass
            yt_vid = _extract_yt_video_id_from_url(raw)
            if yt_vid and site:
                site_vids.add((site, yt_vid))
    if video_id and site:
        site_vids.add((site, str(video_id).strip()))
    return urls, site_vids


def _collect_registered_media_on_cursor(
    cur: sqlite3.Cursor,
    target: Path,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (matched_video_rows, matched_history_rows) whose audio_path or video_path resolves to target."""
    v_rows = cur.execute(
        """
        SELECT id, url, video_id, source_site, audio_path, video_path
        FROM videos
        WHERE audio_path IS NOT NULL OR video_path IS NOT NULL
        ORDER BY id ASC
        """
    ).fetchall()
    matched_videos: List[Dict[str, Any]] = []
    for r in v_rows:
        ap = from_storage_path(r[4]) if r[4] else None
        vp = from_storage_path(r[5]) if r[5] else None
        ma = _same_path(ap, target)
        mv = _same_path(vp, target)
        if ma or mv:
            matched_videos.append(
                {
                    "id": int(r[0]),
                    "url": r[1],
                    "video_id": r[2],
                    "source_site": r[3],
                    "match_audio": ma,
                    "match_video": mv,
                }
            )

    h_rows = cur.execute(
        """
        SELECT id, video_id, audio_path, video_path
        FROM history
        WHERE audio_path IS NOT NULL OR video_path IS NOT NULL
        ORDER BY id ASC
        """
    ).fetchall()
    matched_history: List[Dict[str, Any]] = []
    for r in h_rows:
        ap = from_storage_path(r[2]) if r[2] else None
        vp = from_storage_path(r[3]) if r[3] else None
        ma = _same_path(ap, target)
        mv = _same_path(vp, target)
        if ma or mv:
            matched_history.append(
                {
                    "id": int(r[0]),
                    "video_id": int(r[1]) if r[1] is not None else None,
                    "match_audio": ma,
                    "match_video": mv,
                }
            )

    return matched_videos, matched_history


def _find_transcriptions_on_cursor(
    cur: sqlite3.Cursor,
    matched_videos: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not matched_videos:
        return []
    vid_map = {int(v["id"]): v for v in matched_videos}
    placeholders = ",".join("?" for _ in vid_map)
    rows = cur.execute(
        f"""
        SELECT
            t.id AS transcription_id,
            t.video_id AS video_id,
            v.title AS title,
            COALESCE(t.source_kind, 'whisper') AS source_kind,
            COALESCE(t.is_effective, 1) AS is_effective
        FROM transcriptions t
        JOIN videos v ON t.video_id = v.id
        WHERE t.video_id IN ({placeholders})
        ORDER BY t.id ASC
        """,
        tuple(sorted(vid_map.keys())),
    ).fetchall()
    users: List[Dict[str, Any]] = []
    for r in rows:
        vid = int(r[1])
        vm = vid_map[vid]
        ma = bool(vm["match_audio"])
        mv = bool(vm["match_video"])
        users.append(
            {
                "transcription_id": int(r[0]),
                "video_id": vid,
                "title": r[2],
                "source_kind": r[3],
                "is_effective": int(r[4]),
                "kind": "both" if (ma and mv) else ("audio" if ma else "video"),
            }
        )
    return users


def _find_active_jobs_on_cursor(
    cur: sqlite3.Cursor,
    target: Path,
    matched_videos: Sequence[Dict[str, Any]],
) -> List[str]:
    """Return IDs of draft, queued or running jobs referencing target path OR any owner video
    (by local path, batch item, link/equivalent URL, or result_video_id)."""
    owner_vids: Set[int] = {int(v["id"]) for v in matched_videos}
    owner_urls: Set[str] = set()
    owner_site_vids: Set[Tuple[str, str]] = set()
    for v in matched_videos:
        u_keys, sv_keys = _url_keys(
            v.get("url"),
            video_id=v.get("video_id"),
            source_site=v.get("source_site"),
        )
        owner_urls |= u_keys
        owner_site_vids |= sv_keys

    def _candidate_matches(cand: str) -> bool:
        if not cand:
            return False
        if _same_path(cand, target):
            return True
        if owner_urls or owner_site_vids:
            c_urls, c_svs = _url_keys(cand)
            if c_urls & owner_urls:
                return True
            if c_svs & owner_site_vids:
                return True
        return False

    rows = cur.execute(
        """
        SELECT id, input_type, input_value, result_video_id
        FROM jobs
        WHERE status IN ('draft', 'queued', 'running')
        ORDER BY id ASC
        """
    ).fetchall()

    matched: List[str] = []
    for jid, input_type, input_value, result_video_id in rows:
        if result_video_id is not None and int(result_video_id) in owner_vids:
            matched.append(str(jid))
            continue
        if not input_value:
            continue
        if input_type == "batch":
            try:
                items = json.loads(input_value)
            except Exception:
                items = []
            for it in items if isinstance(items, list) else []:
                cand = None
                if isinstance(it, str):
                    cand = it
                elif isinstance(it, (list, tuple)) and len(it) >= 2:
                    cand = str(it[1])
                elif isinstance(it, dict):
                    cand = str(it.get("url") or it.get("path") or it.get("input_value") or "")
                if cand and _candidate_matches(cand):
                    matched.append(str(jid))
                    break
        else:
            if _candidate_matches(str(input_value)):
                matched.append(str(jid))
    return matched


def find_transcriptions_using_media(media_path: str) -> List[Dict[str, Any]]:
    """Return all transcriptions whose video record references `media_path` (audio_path or video_path)."""
    ensure_database_ready()
    target = Path(media_path).expanduser().resolve()

    conn = _connect()
    try:
        cur = conn.cursor()
        matched_videos, _ = _collect_registered_media_on_cursor(cur, target)
        return _find_transcriptions_on_cursor(cur, matched_videos)
    finally:
        conn.close()


def _collect_owner_videos_for_jobs_on_cursor(
    cur: sqlite3.Cursor,
    matched_videos: Sequence[Dict[str, Any]],
    matched_history: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return owner video dicts for active-job checks: matched_videos PLUS any video
    referenced by history.video_id (used ONLY for job checks, never for clearing videos
    media refs or changing the transcription confirmation list)."""
    owners: List[Dict[str, Any]] = list(matched_videos)
    seen_ids: Set[int] = {int(v["id"]) for v in matched_videos}
    extra_ids = sorted(
        {
            int(h["video_id"])
            for h in matched_history
            if h.get("video_id") is not None and int(h["video_id"]) not in seen_ids
        }
    )
    if extra_ids:
        ph = ",".join("?" for _ in extra_ids)
        rows = cur.execute(
            f"""
            SELECT id, url, video_id, source_site
            FROM videos
            WHERE id IN ({ph})
            ORDER BY id ASC
            """,
            tuple(extra_ids),
        ).fetchall()
        for r in rows:
            owners.append(
                {
                    "id": int(r[0]),
                    "url": r[1],
                    "video_id": r[2],
                    "source_site": r[3],
                }
            )
    return owners


def find_active_jobs_using_media(media_path: str) -> List[str]:
    """Return IDs of draft, queued or running jobs referencing `media_path` or its owner video."""
    ensure_database_ready()
    target = Path(media_path).expanduser().resolve()

    conn = _connect()
    try:
        cur = conn.cursor()
        matched_videos, matched_history = _collect_registered_media_on_cursor(cur, target)
        owner_videos = _collect_owner_videos_for_jobs_on_cursor(cur, matched_videos, matched_history)
        return _find_active_jobs_on_cursor(cur, target, owner_videos)
    finally:
        conn.close()


def delete_media_file(
    media_path: str,
    *,
    confirmed_transcription_ids: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """Safely delete a registered media file on disk while keeping transcription texts intact (contract §10.7).

    - Refuses directories, protected internal files (DB, WAL/SHM/journal, backups, config,
      RAG DB/corpus/manifest/queue/locks, logs), and symlinks pointing to them.
    - Enforces isolated-root write boundary (config.assert_write_allowed) BEFORE opening SQLite.
    - Runs registration check, active-job check, confirmation check, DB cleanup, and file unlink
      under a single BEGIN IMMEDIATE transaction so no job can enter mid-delete and any unlink
      failure rolls back DB references cleanly.
    - Clears audio_path / video_path in videos (even without transcriptions) and in history
      (preserving the history record itself and all transcription texts).
    """
    raw_path = Path(media_path).expanduser()
    # Enforce isolated data-dir boundary and internal-file protection BEFORE opening SQLite
    target = assert_write_allowed(raw_path, operation="delete_media_file")
    resolved_target = target.resolve()
    assert_write_allowed(resolved_target, operation="delete_media_file")

    protected_reason = _protected_internal_reason(raw_path, resolved_target)
    if protected_reason:
        raise InvalidMediaTargetError(
            f"Recusado: {protected_reason} ({media_path})."
        )

    ensure_database_ready()
    conn = _connect()
    try:
        conn.isolation_level = None
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            matched_videos, matched_history = _collect_registered_media_on_cursor(cur, resolved_target)
            if not matched_videos and not matched_history:
                raise InvalidMediaTargetError(
                    f"Recusado: o arquivo não está registrado como mídia em videos ou history ({resolved_target})."
                )

            owner_videos = _collect_owner_videos_for_jobs_on_cursor(cur, matched_videos, matched_history)
            active_jobs = _find_active_jobs_on_cursor(cur, resolved_target, owner_videos)
            if active_jobs:
                raise MediaInUseByJobError(
                    f"Não é possível apagar a mídia enquanto houver trabalho na fila ou em execução: {active_jobs}",
                    job_ids=active_jobs,
                )

            using = _find_transcriptions_on_cursor(cur, matched_videos)
            expected_ids = sorted({int(u["transcription_id"]) for u in using})
            provided_ids = sorted({int(x) for x in (confirmed_transcription_ids or [])})
            if provided_ids != expected_ids:  # Also when nobody uses it any more: the list shown is stale.
                raise MediaConfirmationRequiredError(
                    f"Confirmação obrigatória: esta mídia é usada pelas transcrições {expected_ids}.",
                    transcriptions=using,
                )

            video_ids_updated: List[int] = []
            for vm in matched_videos:
                vid = int(vm["id"])
                clear_a = bool(vm["match_audio"])
                clear_v = bool(vm["match_video"])
                if clear_a and clear_v:
                    cur.execute(
                        "UPDATE videos SET audio_path = NULL, video_path = NULL WHERE id = ?",
                        (vid,),
                    )
                    video_ids_updated.append(vid)
                elif clear_a:
                    cur.execute("UPDATE videos SET audio_path = NULL WHERE id = ?", (vid,))
                    video_ids_updated.append(vid)
                elif clear_v:
                    cur.execute("UPDATE videos SET video_path = NULL WHERE id = ?", (vid,))
                    video_ids_updated.append(vid)

            history_ids_updated: List[int] = []
            for hm in matched_history:
                hid = int(hm["id"])
                clear_a = bool(hm["match_audio"])
                clear_v = bool(hm["match_video"])
                if clear_a and clear_v:
                    cur.execute(
                        "UPDATE history SET audio_path = NULL, video_path = NULL WHERE id = ?",
                        (hid,),
                    )
                    history_ids_updated.append(hid)
                elif clear_a:
                    cur.execute("UPDATE history SET audio_path = NULL WHERE id = ?", (hid,))
                    history_ids_updated.append(hid)
                elif clear_v:
                    cur.execute("UPDATE history SET video_path = NULL WHERE id = ?", (hid,))
                    history_ids_updated.append(hid)

            # Unlink INSIDE the transaction so any OSError rolls back DB reference cleanup
            existed = resolved_target.exists() and resolved_target.is_file()
            if existed:
                resolved_target.unlink()

            cur.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return {
        "deleted": existed,
        "path": str(resolved_target),
        "affected_transcription_ids": expected_ids,
        "updated_video_ids": video_ids_updated,
        "updated_history_ids": history_ids_updated,
    }
