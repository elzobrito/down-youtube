"""Toolkit-agnostic Settings, Backup Restore and Memory upkeep service (contract §10.4–10.6).

Never imports tkinter or PySide6.
Reuses database.set_settings_bulk and database.restore_database_guarded directly
without duplicating transaction, maintenance, or migration logic.
"""

from __future__ import annotations

import math
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from config import Config, DEFAULT_SETTINGS
from core.audio import normalize_asr_preprocess_preset
from database import (
    ActiveWorkError,
    CorruptDatabaseError,
    _connect,
    _is_corrupt_db_error,
    ensure_database_ready,
    get_setting,
    restore_database_guarded,
    set_settings_bulk,
)
from utils.backup import BackupCheckError, backup_database, quick_check

__all__ = [
    "ActiveWorkError",
    "CorruptDatabaseError",
    "SettingsError",
    "backup_database",
    "form_values",
    "get_all_settings",
    "get_setting_value",
    "memory_health",
    "memory_prune",
    "memory_reconcile",
    "memory_reindex",
    "missing_files",
    "save_settings",
    "restore_backup",
    "restore_keeping_copy",
    "validate_form",
]

FLAGS = (
    "keep_audio", "keep_video", "video_download_best_quality", "audio_download_best_quality",
    "use_streaming_pipeline", "notifications_enabled", "whisper_use_gpu", "whisper_prefer_silence_chunks",
    "whisper_vad_enabled", "whisper_suppress_nst", "rag_enabled",
)
PATHS = ("ffmpeg_path", "whisper_cli", "whisper_model", "output_dir", "cookies_path", "whisper_vad_model")
TEXTS = (
    "whisper_language", "ollama_url", "ollama_model", "transcript_improvement_model",
    "rag_embedding_provider", "rag_embedding_model", "rag_sqlite_cli",
)
MINUTES = {"whisper_long_audio_threshold_seconds": ("3600", "600"), "whisper_chunk_seconds": ("1800", "300")}
# Mínimo e máximo. O whisper.cpp recusa mais de 8 decodificadores.
INTEGERS = {
    "whisper_threads": (0, None), "whisper_beam_size": (1, 8), "whisper_best_of": (1, 8),
    "whisper_max_context": (-1, None),
}
EXECUTABLES = ("ffmpeg_path", "whisper_cli")


class SettingsError(ValueError):
    """Formulário recusado. problems: {chave: motivo}."""

    def __init__(self, problems: Dict[str, str]):
        super().__init__("; ".join(problems.values()))
        self.problems = problems


def _number(text: Any) -> float:
    value = float(str(text).strip().replace(",", "."))
    if not math.isfinite(value):
        raise ValueError(text)
    return value


def old_minutes(stored: Dict[str, Optional[str]]) -> bool:
    """O padrão antigo só vale como par, como no trabalho (worker e job_options). 60 minutos
    com outro pedaço é escolha do usuário."""
    return all(stored.get(key) == old for key, (old, _) in MINUTES.items())


def form_values(stored: Dict[str, Optional[str]]) -> Dict[str, Any]:
    """Configurações gravadas no formato da tela: marcações como bool e durações em minutos."""
    values: Dict[str, Any] = {}
    for key in FLAGS:
        values[key] = (stored.get(key) or DEFAULT_SETTINGS[key]) == "1"
    for key in (*PATHS, *TEXTS, *INTEGERS, "whisper_chunk_overlap_seconds"):
        value = stored.get(key)
        values[key] = str(DEFAULT_SETTINGS.get(key, "") if value is None else value)
    legacy = old_minutes(stored)
    for key, (_, current) in MINUTES.items():
        try:
            seconds = _number(current if legacy else stored.get(key))
        except ValueError:
            seconds = _number(current)
        values[key] = f"{seconds / 60:g}".replace(".", ",")
    values["asr_audio_preprocess"] = normalize_asr_preprocess_preset(stored.get("asr_audio_preprocess"))
    return values


def validate_form(values: Dict[str, Any]) -> Dict[str, str]:
    """Converte o formulário inteiro para gravação ou recusa com todos os problemas de uma vez."""
    problems: Dict[str, str] = {}
    result = {key: "1" if values[key] else "0" for key in FLAGS}
    for key in PATHS:
        path = str(values[key]).strip()
        result[key] = os.path.expanduser(path) if path.startswith("~") else path
    for key in TEXTS:
        result[key] = str(values[key]).strip() or DEFAULT_SETTINGS[key]
    for key in EXECUTABLES + ("whisper_model",):
        if not result[key]:
            problems[key] = "Informe o caminho."
    if not result["ollama_url"].lower().startswith(("http://", "https://")):
        problems["ollama_url"] = "O endereço deve começar com http:// ou https://."
    result["asr_audio_preprocess"] = normalize_asr_preprocess_preset(values["asr_audio_preprocess"])
    for key, (low, high) in INTEGERS.items():
        text = str(values[key]).strip() or DEFAULT_SETTINGS[key]
        try:
            number = int(text)
            if number < low or (high is not None and number > high):
                raise ValueError(text)
        except ValueError:
            problems[key] = (f"Use um número inteiro de {low} a {high}." if high is not None
                             else f"Use um número inteiro a partir de {low}.")
        else:
            result[key] = str(number)
    for key in MINUTES:
        try:
            seconds = round(_number(values[key]) * 60)
            if seconds <= 0:
                raise ValueError(seconds)
        except ValueError:
            problems[key] = "Use um número de minutos maior que zero."
        else:
            result[key] = str(seconds)
    key = "whisper_chunk_overlap_seconds"
    try:
        overlap = int(_number(values[key]))
        if overlap < 0:
            raise ValueError(overlap)
    except ValueError:
        problems[key] = "Use um número de segundos a partir de zero."
    else:
        result[key] = str(overlap)
        if "whisper_chunk_seconds" in result and overlap >= int(result["whisper_chunk_seconds"]):
            problems[key] = "A repetição deve ser menor que o pedaço."
    if problems:
        raise SettingsError(problems)
    return result


def missing_files(values: Dict[str, str]) -> List[str]:
    """Chaves cujo arquivo não existe. Serve de aviso: o programa pode ser instalado depois."""
    missing = []
    for key in PATHS:
        path = values.get(key)
        if not path or key == "output_dir":
            continue
        if not (Path(path).is_file() or (key in EXECUTABLES and shutil.which(path))):
            missing.append(key)
    return missing


def get_setting_value(key: str, default: Optional[str] = None) -> Optional[str]:
    ensure_database_ready()
    val = get_setting(key)
    return default if val is None else val


def get_all_settings() -> Dict[str, Optional[str]]:
    ensure_database_ready()
    conn = _connect()
    try:
        rows = conn.execute("SELECT key, value FROM settings ORDER BY key ASC").fetchall()
        return {str(k): v for k, v in rows}
    finally:
        conn.close()


def save_settings(values: Dict[str, Any]) -> None:
    """Persist all settings atomically in a single SQLite transaction (GUI-PERF-007)."""
    ensure_database_ready()
    set_settings_bulk(values)


def restore_backup(
    backup_path: str,
    *,
    destination_path: Optional[str] = None,
    allow_corrupt_destination: bool = False,
    before_replace_hook: Optional[Callable[[Path, Path], None]] = None,
) -> Path:
    """Restore a validated SQLite backup into the active DB via SQLite Backup API.

    Delegates directly to database.restore_database_guarded (maintenance marker,
    migration of older backups, SQLite Online Backup API without WAL).
    """
    return restore_database_guarded(
        backup_path,
        destination_path=destination_path,
        allow_corrupt_destination=allow_corrupt_destination,
        before_replace_hook=before_replace_hook,
    )


def restore_keeping_copy(backup_path: str, *, allow_corrupt_destination: bool = False) -> Path:
    """Restaura depois de copiar o banco atual para a pasta de backups. Devolve essa cópia.

    A cópia é feita com o backup já conferido e as gravações bloqueadas. Se ela falhar,
    nada é restaurado.
    """
    source = Path(backup_path)
    try:
        healthy = source.is_file() and quick_check(source) == "ok"
    except sqlite3.DatabaseError:
        healthy = False
    if not healthy:
        raise ValueError("O arquivo escolhido está danificado ou não é um backup do aplicativo.")
    copies = []

    def keep_current(_staged: Path, destination: Path) -> None:
        try:
            copies.append(backup_database(source_path=destination))
        except Exception as exc:
            if not (isinstance(exc, BackupCheckError) or _is_corrupt_db_error(exc)):
                raise
            if not allow_corrupt_destination:
                raise CorruptDatabaseError("O banco de dados atual está danificado.") from exc
            folder = Path(Config().backups_dir)
            copy = folder / f"{destination.stem}.danificado-{datetime.now():%Y%m%d-%H%M%S}{destination.suffix}"
            shutil.copy2(destination, copy)
            copies.append(copy)

    restore_backup(backup_path, allow_corrupt_destination=allow_corrupt_destination,
                   before_replace_hook=keep_current)
    return copies[0]


# Memória (rag-sqlite). As funções longas param entre um item e outro quando stop é acionado.


def memory_health() -> Dict[str, Any]:
    from core import rag_bridge

    health = rag_bridge.health()
    if not health.get("ok"):
        raise RuntimeError(str(health.get("error") or "A memória não respondeu."))
    stats = rag_bridge.stats()
    if stats.get("ok") is False:
        raise RuntimeError(str(stats.get("error") or "A memória não respondeu."))
    return {"documents": stats.get("documents", 0), "chunks": stats.get("chunks", 0)}


def _memory_run(stop, publish, steps) -> Dict[str, Any]:
    errors, done = [], 0
    for number, (work, tid) in enumerate(steps, 1):
        if stop.is_set():
            break
        publish((number, len(steps)))
        result = work(tid)
        done += 1
        if result.get("status") == "error":
            errors.append(str(result.get("error")))
    return {"done": done, "total": len(steps), "errors": errors}


def memory_reindex(stop, publish) -> Dict[str, Any]:
    """Indexa todas as transcrições com texto, depois de um backup verificado."""
    from core import rag_bridge as rag

    backup = backup_database()
    steps = [(rag.index_transcription, tid) for tid in sorted(rag.app_text_transcription_ids())]
    return {**_memory_run(stop, publish, steps), "backup": str(backup)}


def memory_prune(stop, publish) -> Dict[str, Any]:
    """Retira da memória o que não existe mais na biblioteca."""
    from core import rag_bridge as rag

    rag.ensure_memory_base()
    known = rag.projected_transcription_ids() | rag.rag_indexed_transcription_ids()
    orphans = known - rag.app_text_transcription_ids()
    return _memory_run(stop, publish, [(rag.forget_transcription, tid) for tid in sorted(orphans)])


def memory_reconcile(stop, publish) -> Dict[str, Any]:
    """Acrescenta o que falta, retira o que sobra e processa os pedidos pendentes."""
    from core import rag_bridge as rag
    from database import count_rag_jobs_by_status

    rag.ensure_memory_base()
    library = rag.app_text_transcription_ids()
    indexed, projected = rag.rag_indexed_transcription_ids(), rag.projected_transcription_ids()
    steps = [(rag.index_transcription, tid) for tid in sorted(library - (indexed & projected))]
    steps += [(rag.forget_transcription, tid) for tid in sorted(indexed - library)]
    report = _memory_run(stop, publish, steps)
    for _ in range(min(100, count_rag_jobs_by_status("queued") + count_rag_jobs_by_status("error"))):
        if stop.is_set():
            break
        rag.process_queue(max_jobs=1)
    return report
