from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional


DATA_DIR_ENV_VAR = "YT_TRANSCRIBER_DATA_DIR"
_LEGACY_SENTINELS = (
    "youtube_transcriber.db",
    "youtube_rag.sqlite",
    "rag_corpus",
    "rag_manifest.jsonl",
    "rag_index_queue.jsonl",
)


class DataMigrationRequiredError(RuntimeError):
    """Raised when legacy data exists without v2/ and without YT_TRANSCRIBER_DATA_DIR."""


class IsolatedWriteError(PermissionError):
    """Raised when a write, replace, or delete targets a path outside YT_TRANSCRIBER_DATA_DIR."""


def _has_legacy_data(legacy_root: Path) -> bool:
    if not legacy_root.exists():
        return False
    for name in _LEGACY_SENTINELS:
        if (legacy_root / name).exists():
            return True
    return False


def _format_legacy_migration_message(legacy_root: Path, v2_dir: Path) -> str:
    return (
        f"Dados da versão anterior foram encontrados em {legacy_root}, mas a nova pasta "
        f"de dados ({v2_dir}) ainda não foi preparada.\n"
        "O aplicativo foi interrompido sem abrir nem alterar seus dados antigos.\n"
        "Para preparar os dados com segurança, execute:\n"
        "  python -m utils.data_upgrade           (simulação, sem alterar nada)\n"
        "  python -m utils.data_upgrade --executar (prepara a pasta v2 e protege o banco antigo)\n"
        f"Para desenvolvimento ou testes isolados, defina {DATA_DIR_ENV_VAR}=<pasta_isolada>."
    )


class Config:
    _instance = None
    _lock = threading.RLock()

    def __new__(cls):
        instance = cls._instance
        if instance is None:
            with cls._lock:
                instance = cls._instance
                if instance is None:
                    candidate = super().__new__(cls)
                    candidate._load_config()
                    cls._instance = candidate
                    instance = candidate
        return instance

    def _load_config(self):
        env_dir = (os.environ.get(DATA_DIR_ENV_VAR) or "").strip()
        if env_dir:
            self.isolated_mode = True
            self.portable_mode = False
            self.app_base_dir = None
            resolved_root = Path(env_dir).expanduser().resolve(strict=False)
            self._isolated_root = resolved_root
            self.data_dir = resolved_root
            self.data_dir.mkdir(parents=True, exist_ok=True)

            self.tmp_dir = resolved_root / "tmp"
            self.cache_dir = resolved_root / "cache"
            self.output_dir_default = resolved_root / "output"
            self.backups_dir = resolved_root / "backups"
            self.thumbnails_dir = resolved_root / "thumbnails"
            self.models_dir = resolved_root / "models"

            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            self.cache_dir.mkdir(parents=True, exist_ok=True)

            os.environ["TMPDIR"] = str(self.tmp_dir)
            tempfile.tempdir = str(self.tmp_dir)
            os.environ["XDG_CACHE_HOME"] = str(self.cache_dir)
        else:
            self.isolated_mode = False
            self._isolated_root = None
            self.portable_mode = os.path.exists("portable.flag")
            if self.portable_mode:
                self.app_base_dir = Path(".").resolve()
                legacy_root = self.app_base_dir / "data"
            else:
                self.app_base_dir = None
                legacy_root = Path.home() / ".youtube_transcriber"

            v2_dir = legacy_root / "v2"
            if not v2_dir.exists() and _has_legacy_data(legacy_root):
                raise DataMigrationRequiredError(
                    _format_legacy_migration_message(legacy_root, v2_dir)
                )

            self.data_dir = v2_dir
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.tmp_dir = self.data_dir / "tmp"
            self.cache_dir = self.data_dir / "cache"
            self.output_dir_default = Path.home() / "Downloads" / "Transcricoes"
            self.backups_dir = self.data_dir / "backups"
            self.thumbnails_dir = self.data_dir / "thumbnails"
            self.models_dir = self.data_dir / "models"

        self.db_path = self.data_dir / "youtube_transcriber.db"

    @property
    def isolated_root(self) -> Optional[Path]:
        return getattr(self, "_isolated_root", None)

    def assert_within_isolated_root(self, target_path, *, operation: str = "write") -> Path:
        """Verify target_path stays inside the resolved isolation root (resolving symlinks)."""
        target = Path(target_path).expanduser()
        if not getattr(self, "isolated_mode", False):
            return target
        root = getattr(self, "_isolated_root", None)
        if root is None:
            return target
        root_resolved = Path(root).resolve(strict=False)
        resolved = target.resolve(strict=False)
        if resolved != root_resolved and not resolved.is_relative_to(root_resolved):
            raise IsolatedWriteError(
                f"Operação '{operation}' recusada fora da pasta isolada "
                f"({root_resolved}): destino resolvido = {resolved}"
            )
        return resolved

    def ensure_dir(self, path):
        target = Path(path)
        self.assert_within_isolated_root(target, operation="mkdir")
        target.mkdir(parents=True, exist_ok=True)
        return target


def assert_write_allowed(target_path, *, operation: str = "write") -> Path:
    return Config().assert_within_isolated_root(target_path, operation=operation)


def resolve_safe_output_dir(
    raw_output_dir: Optional[str],
    *,
    logger: Optional[Callable[[str], None]] = None,
) -> str:
    """Resolve output_dir, replacing external paths with <isolated_root>/output in isolated mode."""
    cfg = Config()
    if not getattr(cfg, "isolated_mode", False):
        if raw_output_dir:
            return str(raw_output_dir)
        return str(Path.home() / "Downloads" / "Transcricoes")

    root = cfg.isolated_root
    assert root is not None
    default_out = (root / "output").resolve(strict=False)
    if not raw_output_dir or not str(raw_output_dir).strip():
        default_out.mkdir(parents=True, exist_ok=True)
        return str(default_out)

    candidate = Path(str(raw_output_dir)).expanduser().resolve(strict=False)
    if candidate == root or candidate.is_relative_to(root):
        return str(candidate)

    default_out.mkdir(parents=True, exist_ok=True)
    msg = (
        "⚠️ Pasta de saída externa ignorada no modo isolado; "
        f"usando subpasta padrão isolada ({default_out.name})."
    )
    if logger is not None:
        try:
            logger(msg)
        except Exception:
            pass
    else:
        logging.warning(msg)
    return str(default_out)


def stage_cookies_for_isolated_mode(source_cookies_path: Path) -> Path:
    """In isolated mode, copy cookies into <isolated_root>/tmp with 0600 permissions so
    yt-dlp never rewrites the external production cookies file."""
    src = Path(source_cookies_path)
    cfg = Config()
    if not getattr(cfg, "isolated_mode", False):
        return src
    root = cfg.isolated_root
    assert root is not None
    tmp_dir = root / "tmp"
    cfg.assert_within_isolated_root(tmp_dir, operation="stage_cookies_dir")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dst = tmp_dir / "cookies_isolated.txt"
    cfg.assert_within_isolated_root(dst, operation="stage_cookies")
    # Create/overwrite with 0600 permissions without leaking contents or full path
    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(dst, 0o600)
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
    except Exception:
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.chmod(dst, 0o600)
    return dst


DEFAULT_SETTINGS = {
    "ffmpeg_path": r"C:\FFMPEG\bin\ffmpeg.exe",
    "whisper_cli": "whisper-cli",
    "whisper_model": "ggml-small.bin",
    "whisper_language": "portuguese",
    "output_dir": str(Path.home() / "Downloads" / "Transcricoes"),
    "keep_audio": "0",
    "keep_video": "0",
    # When "1" and keep_video is on: yt-dlp best possible video+audio (may use MKV/AV1/VP9)
    "video_download_best_quality": "0",
    # When "1": best audio stream + better clients; if keep_audio, preserve HQ m4a/opus + WAV for Whisper
    "audio_download_best_quality": "0",
    "whisper_threads": "0",
    "whisper_beam_size": "1",
    "whisper_best_of": "1",
    "whisper_use_gpu": "0",
    # Long-audio anti-hallucination: short, overlapped, silence-aware chunks.
    "whisper_long_audio_threshold_seconds": "600",  # > 10 minutes
    "whisper_chunk_seconds": "300",  # 5-minute owned intervals
    "whisper_chunk_overlap_seconds": "5",
    "whisper_chunk_silence_search_seconds": "15",
    "whisper_prefer_silence_chunks": "1",
    # whisper.cpp decoder hardening. The worker auto-discovers a nearby Silero model.
    "whisper_vad_enabled": "1",
    "whisper_vad_model": "",
    "whisper_max_context": "0",
    "whisper_suppress_nst": "1",
    "theme": "Light (Custom)",
    "notifications_enabled": "1",
    "ollama_url": "http://localhost:11434",
    "ollama_model": "llama3",
    # Dedicated local model for conservative post-ASR transcript improvement.
    "transcript_improvement_model": "phi4-mini:latest",
    "use_streaming_pipeline": "1",  # Ativar pipeline paralelo por padrão
    # Long-term memory (rag-sqlite projection) — see docs/plans/PLAN-youtube-ltm-rag.md
    "rag_enabled": "1",
    "rag_sqlite_cli": "rag-sqlite",
    "rag_sqlite_root": str(Path.home() / "desenvolvimento" / "rag-sqlite"),
    "rag_db_name": "youtube_rag.sqlite",
    "rag_embedding_provider": "ollama",  # use hash offline/tests; ollama for quality
    "rag_embedding_model": "embeddinggemma",
    "rag_top_k": "8",
    "rag_min_score": "0.15",
    "rag_max_context_chars": "16000",
    "rag_expand_neighbors": "1",
    "rag_default_scope": "video",  # chat default: current video
    "rag_index_on_save": "1",
    "rag_fallback_full_text": "1",
    # ASR audio preprocess presets: off | light | speech (see docs/plans/PLAN-asr-audio-preprocess.md)
    "asr_audio_preprocess": "off",
}


def get_config():
    return Config()
