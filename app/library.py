"""Toolkit-agnostic Library & Text-Source service (contracts §§8, 10.1–10.3; V-01..V-03, V-09, M-03).

Never imports tkinter or PySide6.
"""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from config import Config
from database import (
    ActiveVersionDeletionError,
    VALID_SOURCE_KINDS,
    _connect,
    delete_comparison_group,
    delete_transcription,
    ensure_database_ready,
    from_storage_path,
    get_transcription,
    get_transcription_deletion_impact,
    get_transcription_stats,
    save_transcription,
    switch_effective_transcription,
)


# Language normalization on read (V-02): never rewrites DB rows.
_LANGUAGE_CANONICAL_GROUPS: Dict[str, Tuple[str, ...]] = {
    "pt": ("pt", "pt-br", "pt_br", "pt-pt", "pt_pt", "portuguese", "português", "portugues"),
    "en": ("en", "en-us", "en_us", "en-gb", "en_gb", "english", "inglês", "ingles"),
    "es": ("es", "es-es", "es-la", "es-419", "spanish", "espanhol", "español"),
    "fr": ("fr", "fr-fr", "french", "francês", "frances"),
    "de": ("de", "de-de", "german", "alemão", "alemao"),
    "it": ("it", "it-it", "italian", "italiano"),
    "ja": ("ja", "jp", "japanese", "japonês", "japones"),
    "zh": ("zh", "zh-cn", "zh-tw", "chinese", "chinês", "chines"),
    "ru": ("ru", "russian", "russo"),
    "ko": ("ko", "korean", "coreano"),
}

_ALIAS_TO_CODE: Dict[str, str] = {}
for _code, _aliases in _LANGUAGE_CANONICAL_GROUPS.items():
    for _alias in _aliases:
        _ALIAS_TO_CODE[_alias.lower()] = _code


def normalize_language_code(value: Optional[str]) -> str:
    """Normalize language names/codes ('portuguese' -> 'pt') on read without altering DB rows."""
    if not value:
        return ""
    raw = str(value).strip().lower()
    if raw in _ALIAS_TO_CODE:
        return _ALIAS_TO_CODE[raw]
    if "-" in raw:
        prefix = raw.split("-", 1)[0]
        if prefix in _ALIAS_TO_CODE:
            return _ALIAS_TO_CODE[prefix]
    if "_" in raw:
        prefix = raw.split("_", 1)[0]
        if prefix in _ALIAS_TO_CODE:
            return _ALIAS_TO_CODE[prefix]
    return raw


def language_filter_values(value: Optional[str]) -> Tuple[str, ...]:
    """Return all lowercase DB values matching a normalized language filter (e.g. 'pt' -> ('pt', 'portuguese', ...))."""
    if not value:
        return ()
    raw = str(value).strip().lower()
    code = normalize_language_code(raw)
    if code in _LANGUAGE_CANONICAL_GROUPS:
        vals = set(_LANGUAGE_CANONICAL_GROUPS[code])
        vals.add(raw)
        return tuple(sorted(vals))
    return (raw,)


def _row_to_library_item(row: sqlite3.Row, *, include_snippet: bool = False) -> Dict[str, Any]:
    """Build library item dict using named columns only (never positional indices, V-03)."""
    lang_raw = row["language"]
    item: Dict[str, Any] = {
        "id": int(row["id"]),
        "title": row["title"],
        "channel": row["channel"],
        "language": lang_raw,
        "language_code": normalize_language_code(lang_raw),
        "word_count": int(row["word_count"] or 0),
        "duration": row["duration_seconds"],
        "created_at": str(row["created_at"]) if row["created_at"] is not None else None,
        "is_used": bool(row["is_used"]),
        "video_id": int(row["video_id"]) if row["video_id"] is not None else None,
        "source_kind": row["source_kind"] or "whisper",
        "source_language": row["source_language"],
        "comparison_group": row["comparison_group"],
        "is_effective": int(row["is_effective"]),
    }
    if include_snippet and "snippet" in row.keys():
        item["snippet"] = row["snippet"]
    return item


def _escape_like(value: str, escape: str = "\\") -> str:
    """Escape SQL LIKE wildcards (%, _) and the escape character itself."""
    return (
        str(value)
        .replace(escape, escape + escape)
        .replace("%", escape + "%")
        .replace("_", escape + "_")
    )


def _media_filename_matches(path_str: Optional[str], query_lower: Optional[str]) -> int:
    """Return 1 iff `query_lower` matches the filename (last path segment, / or \\)
    without matching solely inside the file extension. Full filename with extension matches."""
    if not path_str or not query_lower:
        return 0
    norm = str(path_str).replace("\\", "/").rstrip("/")
    if not norm:
        return 0
    name = norm.rsplit("/", 1)[-1]
    if not name:
        return 0
    q = str(query_lower).lower()
    name_low = name.lower()
    if q not in name_low:
        return 0
    if "." in name_low and not name_low.startswith("."):
        stem_low, ext_low = name_low.rsplit(".", 1)
        if q in stem_low:
            return 1
        # Reject matches that lie purely within the extension (e.g. 'm4a' or '.m4a')
        if q in ext_low or q in f".{ext_low}":
            return 0
        return 1
    return 1


def query_transcriptions(
    *,
    query: Optional[str] = None,
    language: Optional[str] = None,
    is_used: Optional[bool] = None,
    source_kind: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """Paginated, filtered SQL query over active (is_effective=1) transcriptions with total count.

    - V-01: real SQL pagination (LIMIT/OFFSET) + total count.
    - V-02: language filter matches normalized aliases ('pt' <-> 'portuguese') on read.
    - V-03: named columns only; title is always v.title, never video_id.
    - M-03: query searches content, title, channel, and media filename ONLY (no URL or
            directory paths, no matching extension alone, escaped LIKE wildcards) with a
            single row per transcription.
    """
    ensure_database_ready()
    eff_limit = max(1, int(limit))
    eff_offset = max(0, int(offset))

    where_clauses: List[str] = ["COALESCE(t.is_effective, 1) = 1"]
    params: List[Any] = []

    if language and str(language).strip().lower() not in ("all", "todos", "*"):
        lang_vals = language_filter_values(language)
        if lang_vals:
            ph = ",".join("?" for _ in lang_vals)
            where_clauses.append(f"LOWER(COALESCE(t.language, '')) IN ({ph})")
            params.extend(lang_vals)

    if is_used is not None:
        where_clauses.append("COALESCE(t.is_used, 0) = ?")
        params.append(1 if is_used else 0)

    if source_kind and str(source_kind).strip():
        sk = str(source_kind).strip().lower()
        where_clauses.append("COALESCE(t.source_kind, 'whisper') = ?")
        params.append(sk)

    clean_q = (query or "").strip()
    if clean_q:
        like_pat = f"%{_escape_like(clean_q)}%"
        q_low = clean_q.lower()
        where_clauses.append(
            "("
            "COALESCE(ar.improved_text, t.full_text, '') LIKE ? ESCAPE '\\' "
            "OR COALESCE(v.title, '') LIKE ? ESCAPE '\\' "
            "OR COALESCE(v.channel, '') LIKE ? ESCAPE '\\' "
            "OR (v.audio_path IS NOT NULL AND qt_media_filename_match(v.audio_path, ?) = 1) "
            "OR (v.video_path IS NOT NULL AND qt_media_filename_match(v.video_path, ?) = 1)"
            ")"
        )
        params.extend([like_pat, like_pat, like_pat, q_low, q_low])

    where_sql = " AND ".join(where_clauses)
    base_from = (
        "FROM transcriptions t "
        "JOIN videos v ON t.video_id = v.id "
        "LEFT JOIN transcription_revisions ar "
        "  ON ar.transcription_id = t.id "
        " AND ar.is_active = 1 "
        " AND ar.status = 'approved' "
        f"WHERE {where_sql}"
    )

    conn = _connect()
    conn.row_factory = sqlite3.Row
    conn.create_function("qt_media_filename_match", 2, _media_filename_matches, deterministic=True)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) {base_from}", tuple(params)).fetchone()[0])

        snippet_expr = ""
        select_params: List[Any] = []
        if clean_q:
            snippet_expr = (
                ", substr("
                "    COALESCE(ar.improved_text, t.full_text, ''), "
                "    max(1, instr(lower(COALESCE(ar.improved_text, t.full_text, '')), lower(?)) - 50), "
                "    150"
                ") AS snippet"
            )
            select_params.append(clean_q)

        sql = (
            "SELECT "
            "    t.id AS id, "
            "    t.video_id AS video_id, "
            "    v.title AS title, "
            "    v.channel AS channel, "
            "    t.language AS language, "
            "    COALESCE(ar.word_count, t.word_count) AS word_count, "
            "    t.duration_seconds AS duration_seconds, "
            "    t.created_at AS created_at, "
            "    COALESCE(t.is_used, 0) AS is_used, "
            "    COALESCE(t.source_kind, 'whisper') AS source_kind, "
            "    t.source_language AS source_language, "
            "    t.comparison_group AS comparison_group, "
            "    COALESCE(t.is_effective, 1) AS is_effective"
            f"{snippet_expr} "
            f"{base_from} "
            "ORDER BY t.created_at DESC, t.id DESC "
            "LIMIT ? OFFSET ?"
        )
        rows = conn.execute(
            sql, tuple(select_params) + tuple(params) + (eff_limit, eff_offset)
        ).fetchall()
    finally:
        conn.close()

    items = [_row_to_library_item(r, include_snippet=bool(clean_q)) for r in rows]
    return {
        "items": items,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
    }


def list_transcriptions(
    *,
    query: Optional[str] = None,
    language: Optional[str] = None,
    is_used: Optional[bool] = None,
    source_kind: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """List active transcriptions preserving API/CLI keys (V-03 fixed: title is always v.title)."""
    page = query_transcriptions(
        query=query,
        language=language,
        is_used=is_used,
        source_kind=source_kind,
        limit=limit,
        offset=offset,
    )
    return page["items"]


def get_transcription_detail(transcription_id: int) -> Optional[Dict[str, Any]]:
    """Load full detail for any transcription by ID (including inactive versions)."""
    ensure_database_ready()
    t = get_transcription(int(transcription_id))
    if not t:
        return None
    if isinstance(t, dict):
        detail = dict(t)
        detail["language_code"] = normalize_language_code(detail.get("language"))
        return detail
    return {"id": int(transcription_id), "data": t}


def library_stats() -> Dict[str, Any]:
    ensure_database_ready()
    return get_transcription_stats()


# --- Version & comparison management (contract §8) ---


def create_comparison_group(
    video_id: int,
    *,
    active_text: str,
    alternative_text: str,
    active_source_kind: str = "whisper",
    alternative_source_kind: str = "caption_author",
    language: str = "portuguese",
    alternative_language: Optional[str] = None,
    model: str = "small",
    comparison_group: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a comparison group with one active (is_effective=1) and one inactive (is_effective=0) version."""
    ensure_database_ready()
    group_id = comparison_group or f"cmp-{uuid.uuid4().hex[:12]}"
    active_id = save_transcription(
        video_id,
        active_text,
        language=language,
        model=model,
        source_kind=active_source_kind,
        source_language=language if active_source_kind != "whisper" else None,
        comparison_group=group_id,
        is_effective=1,
    )
    alt_lang = alternative_language or language
    alt_id = save_transcription(
        video_id,
        alternative_text,
        language=alt_lang,
        model=model if alternative_source_kind == "whisper" else alternative_source_kind,
        source_kind=alternative_source_kind,
        source_language=alt_lang if alternative_source_kind != "whisper" else None,
        comparison_group=group_id,
        is_effective=0,
    )
    return {
        "comparison_group": group_id,
        "active_id": int(active_id),
        "alternative_id": int(alt_id),
    }


def list_video_versions(
    *,
    video_id: Optional[int] = None,
    comparison_group: Optional[str] = None,
    transcription_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """List all versions for a video, comparison_group, or transcription_id."""
    ensure_database_ready()
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        eff_group = comparison_group
        eff_vid = video_id
        if transcription_id is not None and eff_group is None and eff_vid is None:
            ref = conn.execute(
                "SELECT video_id, comparison_group FROM transcriptions WHERE id = ?",
                (int(transcription_id),),
            ).fetchone()
            if ref is None:
                return []
            eff_group = ref["comparison_group"]
            eff_vid = ref["video_id"]

        if eff_group is not None:
            where_sql = "t.comparison_group = ?"
            params: Tuple[Any, ...] = (str(eff_group),)
        elif eff_vid is not None:
            where_sql = "t.video_id = ?"
            params = (int(eff_vid),)
        else:
            return []

        rows = conn.execute(
            f"""
            SELECT
                t.id AS id,
                t.video_id AS video_id,
                v.title AS title,
                v.channel AS channel,
                t.language AS language,
                COALESCE(ar.word_count, t.word_count) AS word_count,
                t.duration_seconds AS duration_seconds,
                t.created_at AS created_at,
                COALESCE(t.is_used, 0) AS is_used,
                COALESCE(t.source_kind, 'whisper') AS source_kind,
                t.source_language AS source_language,
                t.comparison_group AS comparison_group,
                COALESCE(t.is_effective, 1) AS is_effective,
                CASE WHEN ar.id IS NOT NULL THEN 1 ELSE 0 END AS has_approved_revision
            FROM transcriptions t
            JOIN videos v ON t.video_id = v.id
            LEFT JOIN transcription_revisions ar
              ON ar.transcription_id = t.id
             AND ar.is_active = 1
             AND ar.status = 'approved'
            WHERE {where_sql}
            ORDER BY COALESCE(t.is_effective, 1) DESC, t.created_at DESC, t.id DESC
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    out = []
    for r in rows:
        item = _row_to_library_item(r)
        item["has_approved_revision"] = bool(r["has_approved_revision"])
        out.append(item)
    return out


def switch_active_version(target_transcription_id: int) -> Dict[str, Any]:
    """Switch the active (is_effective=1) version inside a comparison_group atomically."""
    ensure_database_ready()
    return switch_effective_transcription(int(target_transcription_id))


def get_delete_options(transcription_id: int) -> Optional[Dict[str, Any]]:
    """Return deletion impact (revisions, chat_sessions, chat_messages, translations) and options."""
    ensure_database_ready()
    impact = get_transcription_deletion_impact(int(transcription_id))
    if impact is None:
        return None
    has_alts = bool(impact["alternatives"])
    is_active = int(impact["is_effective"]) == 1
    if is_active and has_alts:
        modes = ["swap_and_delete", "delete_all", "cancel"]
    else:
        modes = ["single", "cancel"]
    impact["available_modes"] = modes
    return impact


class TranscriptionBusyError(RuntimeError):
    """An AI improvement of this transcription is running, in this or another window."""


def _busy_path(transcription_id: int):
    return Config().data_dir / "improving" / f"{int(transcription_id)}.lock"


def _try_lock(handle) -> bool:
    try:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


@contextmanager
def improving(transcription_id: int, *, wait: float = 0.5):
    """Hold a transcription while it is improved or deleted.

    The operating system drops the lock if the process dies, so nothing stays blocked.
    """
    path = _busy_path(transcription_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        limit = time.monotonic() + wait
        while not _try_lock(handle):
            if time.monotonic() >= limit:
                raise TranscriptionBusyError("Aprimoramento em andamento. Cancele-o antes de excluir.")
            time.sleep(0.02)
        yield
    finally:
        os.close(handle)


def is_improving(transcription_id: int) -> bool:
    if not _busy_path(transcription_id).exists():
        return False
    try:
        with improving(transcription_id, wait=0):
            return False
    except TranscriptionBusyError:
        return True


def delete_version(
    transcription_id: int,
    *,
    mode: str = "single",
    activate_alternative_id: Optional[int] = None,
    confirmed_ids: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """Delete as in _delete_version, refusing while any of the versions is being improved."""
    tid = int(transcription_id)
    ids = {tid}
    if str(mode or "").strip().lower() == "delete_all":
        ids.update(int(x) for x in (confirmed_ids or []))
    with ExitStack() as held:
        for item in sorted(ids):
            held.enter_context(improving(item))
        return _delete_version(tid, mode=mode, activate_alternative_id=activate_alternative_id,
                               confirmed_ids=confirmed_ids)


def _delete_version(
    transcription_id: int,
    *,
    mode: str = "single",
    activate_alternative_id: Optional[int] = None,
    confirmed_ids: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """Delete a transcription version enforcing contract §8 ('Excluir uma versão').

    Modes:
      - 'single': delete non-active or standalone version (raises ActiveVersionDeletionError
                  if active with alternatives).
      - 'swap_and_delete': activate `activate_alternative_id` and delete `transcription_id`
                           in one atomic transaction.
      - 'delete_all': delete ALL versions in the comparison_group; requires `confirmed_ids`
                      matching the exact set of IDs to be removed.
    """
    ensure_database_ready()
    tid = int(transcription_id)
    eff_mode = str(mode or "single").strip().lower()

    if eff_mode == "single":
        return delete_transcription(tid, activate_alternative_id=activate_alternative_id)

    if eff_mode == "swap_and_delete":
        if activate_alternative_id is None:
            raise ActiveVersionDeletionError(
                "Escolha qual versão alternativa deve ser ativada antes de excluir a atual."
            )
        return delete_transcription(tid, activate_alternative_id=int(activate_alternative_id))

    if eff_mode == "delete_all":
        impact = get_transcription_deletion_impact(tid)
        if impact is None:
            return {"deleted_ids": [], "revisions": 0, "chat_sessions": 0, "chat_messages": 0, "translations": 0}
        group = impact.get("comparison_group")
        if not group:
            res = delete_transcription(tid)
            return {
                "deleted_ids": [tid] if res["deleted"] else [],
                "revisions": res["revisions"],
                "chat_sessions": res["chat_sessions"],
                "chat_messages": res["chat_messages"],
                "translations": res["translations"],
            }
        expected_ids = sorted({tid} | {int(a["id"]) for a in impact["alternatives"]})
        provided_ids = sorted({int(x) for x in (confirmed_ids or [])})
        if provided_ids != expected_ids:
            raise ValueError(
                f"Confirmação de exclusão total exige a lista exata de versões a remover: {expected_ids}"
            )
        return delete_comparison_group(group)

    raise ValueError(f"Modo de exclusão inválido: {mode!r}")


def get_memory_status(transcription_id: int) -> Dict[str, Any]:
    """Return memory sync status ('Memória em atualização' when pending) and active full text fallback."""
    from core.rag_bridge import memory_status_for_transcription

    ensure_database_ready()
    return memory_status_for_transcription(int(transcription_id))


def set_transcription_used(transcription_id: int, used: bool) -> bool:
    """Set an explicit value, without toggling a second time on retry."""
    from database import toggle_transcription_used

    ensure_database_ready()
    tid = int(transcription_id)
    row = get_transcription(tid)
    if not row or not row.get("is_effective"):
        raise ValueError("A transcrição não está mais disponível.")
    return bool(toggle_transcription_used(tid, is_used=used))


def select_transcription_view(transcription: Dict[str, Any], mode: str):
    """Return the text, segments and actual view with the same fallback as Tk."""
    if transcription.get("active_revision"):
        if mode == "Estudo":
            return (transcription.get("study_markdown") or "",
                    transcription.get("effective_segments"), mode)
        if mode == "Aprimorada":
            return (transcription.get("effective_text") or "",
                    transcription.get("effective_segments"), mode)
    return transcription.get("full_text") or "", transcription.get("segments"), "Original"


EXPORT_FORMATS = {"txt": "Texto", "srt": "Legendas SRT", "vtt": "Legendas WebVTT",
                  "docx": "Word", "pdf": "PDF", "md": "Markdown"}
TIMED_FORMATS = ("srt", "vtt")


def export_text(path, text: str, segments=None, title: Optional[str] = None) -> Path:
    """Write the given version in the format named by the extension.

    An existing file is only replaced by a complete one.
    """
    from core.exporter import Exporter

    target = Path(path)
    kind = target.suffix.lower().lstrip(".")
    if kind not in EXPORT_FORMATS:
        raise ValueError(f"Formato não suportado: {target.suffix or 'sem extensão'}")
    if kind in TIMED_FORMATS and not segments:
        raise ValueError("Esta versão não tem os tempos necessários para gerar legendas.")
    title = title or "Transcrição"
    text = text or ""
    partial = target.with_name(f".{uuid.uuid4().hex}.{kind}")
    try:
        if kind == "srt":
            Exporter.to_srt(segments, str(partial))
        elif kind == "vtt":
            Exporter.to_vtt(segments, str(partial))
        elif kind == "docx":
            Exporter.to_docx(text, str(partial), title)
        elif kind == "pdf":
            Exporter.to_pdf(text, str(partial), title)
        elif kind == "md":
            Exporter.to_markdown(text, str(partial))
        else:
            Exporter.to_txt(text, str(partial))
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def retranscribe(transcription_id: int) -> str:
    """Put the source of a transcription in the queue, to start when the user wants. Returns the job id."""
    from app import queue

    detail = get_transcription_detail(transcription_id)
    if not detail:
        raise ValueError("A transcrição não está mais disponível.")
    source = str(detail.get("video_url") or "")
    if source.startswith(("http://", "https://")):
        kind = "url"
    else:
        kind = "local"
        kept = (source, detail.get("video_path"), detail.get("audio_path"))
        source = next((str(path) for path in kept if path and Path(path).is_file()), "")
        if not source:
            raise ValueError("O arquivo de origem não está mais na pasta.")
    # O usuário pediu de novo: perguntar sobre duplicidade depois seria repetir a pergunta.
    return queue.add_item(source, input_type=kind, options={"on_duplicate": "reprocess"})
