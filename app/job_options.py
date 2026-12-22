"""Per-job frozen options validation, snapshotting, and sanitization (contract section 4)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from app.cookie_source import BROWSERS
from core.audio import ASR_PREPROCESS_PRESETS, normalize_asr_preprocess_preset
from core.captions import VALID_TEXT_SOURCES, normalize_language_code


class JobOptionsError(ValueError):
    """Raised when job options contain invalid, unknown, or unsupported values."""


# Allowed fields for transcribe jobs (contract section 4: Texto, Whisper, Mídia, Sessão, Destino).
# Machine-specific settings (ffmpeg_path, whisper_cli, ollama_*, notifications) are intentionally excluded.
TEXT_FIELDS = frozenset({"text_source", "caption_language", "on_duplicate"})
WHISPER_FIELDS = frozenset(
    {
        "language",
        "model_path",
        "model_size",
        "model_mtime",
        "device",
        "device_required",
        "threads",
        "beam_size",
        "best_of",
        "vad_enabled",
        "vad_model",
        "long_audio_threshold_seconds",
        "chunk_seconds",
        "chunk_overlap_seconds",
        "prefer_silence_chunks",
        "chunk_silence_search_seconds",
        "max_context",
        "suppress_nst",
    }
)
MEDIA_FIELDS = frozenset(
    {
        "asr_audio_preprocess",
        "keep_audio",
        "keep_video",
        "video_max_height",
        "video_best_quality",
        "audio_best_quality",
        "streaming",
    }
)
SESSION_FIELDS = frozenset({"cookie_source", "cookie_path", "browser_name"})
DEST_FIELDS = frozenset({"output_dir"})

ALLOWED_TRANSCRIBE_OPTION_KEYS = (
    TEXT_FIELDS | WHISPER_FIELDS | MEDIA_FIELDS | SESSION_FIELDS | DEST_FIELDS
)

VALID_ON_DUPLICATE = frozenset({"ask", "skip", "reprocess"})
VALID_ASR_PREPROCESS = frozenset(ASR_PREPROCESS_PRESETS.keys())
SENSITIVE_OPTION_KEYS = frozenset({"cookie_path"})


def _as_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    raise JobOptionsError(f"Opção '{field}' deve ser booleana, recebido: {value!r}")


def _as_int(value: Any, field: str, *, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        raise JobOptionsError(f"Opção '{field}' deve ser inteira, recebido booleano: {value!r}")
    try:
        iv = int(value)
    except (TypeError, ValueError) as exc:
        raise JobOptionsError(f"Opção '{field}' deve ser inteira, recebido: {value!r}") from exc
    if minimum is not None and iv < minimum:
        raise JobOptionsError(f"Opção '{field}' deve ser >= {minimum}, recebido: {iv}")
    return iv


def _as_optional_int(value: Any, field: str, *, minimum: Optional[int] = None) -> Optional[int]:
    if value is None or value == "":
        return None
    return _as_int(value, field, minimum=minimum)


def _as_optional_float(value: Any, field: str) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise JobOptionsError(f"Opção '{field}' deve ser numérica, recebido booleano: {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise JobOptionsError(f"Opção '{field}' deve ser numérica, recebido: {value!r}") from exc


def _as_str(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise JobOptionsError(f"Opção '{field}' deve ser texto, recebido: {type(value).__name__}")
    return value


def _as_optional_str(value: Any, field: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise JobOptionsError(f"Opção '{field}' deve ser texto ou None, recebido: {type(value).__name__}")
    stripped = value.strip()
    return stripped if stripped else None


def stat_model_file(model_path: Optional[str]) -> tuple[Optional[int], Optional[float]]:
    """Return (size_bytes, mtime_float) if model_path exists as a file, else (None, None)."""
    if not model_path:
        return None, None
    try:
        p = Path(model_path).expanduser()
        if p.is_file():
            st = p.stat()
            return int(st.st_size), float(st.st_mtime)
    except OSError:
        pass
    return None, None


def validate_transcribe_options(options: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize a transcribe options dict.

    Rejects unknown keys, invalid types/values, and unsupported options
    (captions/subtitles text_source, malformed device).
    """
    if not isinstance(options, dict):
        raise JobOptionsError("Opções do trabalho devem ser um dicionário.")

    unknown = sorted(set(options.keys()) - ALLOWED_TRANSCRIBE_OPTION_KEYS)
    if unknown:
        raise JobOptionsError(
            f"Opção(ões) desconhecida(s) ou não congelável(is) por trabalho: {', '.join(unknown)}"
        )

    out: Dict[str, Any] = {}

    # Texto
    if "text_source" in options:
        ts = _as_str(options["text_source"], "text_source").strip().lower() or "whisper"
        if ts not in VALID_TEXT_SOURCES:
            raise JobOptionsError(
                f"Origem de texto inválida: '{ts}'. Valores aceitos: {sorted(VALID_TEXT_SOURCES)}"
            )
        out["text_source"] = ts

    if "caption_language" in options:
        cl = _as_optional_str(options["caption_language"], "caption_language")
        out["caption_language"] = normalize_language_code(cl) if cl is not None else None

    if "on_duplicate" in options:
        od = _as_str(options["on_duplicate"], "on_duplicate").strip().lower()
        if od not in VALID_ON_DUPLICATE:
            raise JobOptionsError(
                f"Opção 'on_duplicate' inválida: {od!r}. Valores aceitos: {sorted(VALID_ON_DUPLICATE)}"
            )
        out["on_duplicate"] = od

    # Whisper
    if "language" in options:
        lang = _as_str(options["language"], "language").strip()
        if not lang:
            raise JobOptionsError("Opção 'language' não pode ser vazia.")
        out["language"] = lang

    if "model_path" in options:
        out["model_path"] = _as_str(options["model_path"], "model_path").strip()
    if "model_size" in options:
        out["model_size"] = _as_optional_int(options["model_size"], "model_size", minimum=0)
    if "model_mtime" in options:
        out["model_mtime"] = _as_optional_float(options["model_mtime"], "model_mtime")

    if "device" in options:
        dev = _as_str(options["device"], "device").strip().lower()
        if dev not in ("auto", "cpu") and not re.fullmatch(r"gpu:(0|[1-9][0-9]?)", dev):
            raise JobOptionsError(
                f"Opção 'device' inválida: {dev!r}. Valores aceitos: 'auto', 'cpu' e 'gpu:N'."
            )
        out["device"] = dev

    if "device_required" in options:
        out["device_required"] = _as_bool(options["device_required"], "device_required")

    if "threads" in options:
        out["threads"] = _as_int(options["threads"], "threads", minimum=0)
    if "beam_size" in options:
        out["beam_size"] = _as_int(options["beam_size"], "beam_size", minimum=1)
    if "best_of" in options:
        out["best_of"] = _as_int(options["best_of"], "best_of", minimum=1)
    if "vad_enabled" in options:
        out["vad_enabled"] = _as_bool(options["vad_enabled"], "vad_enabled")
    if "vad_model" in options:
        out["vad_model"] = _as_str(options["vad_model"], "vad_model").strip()
    if "long_audio_threshold_seconds" in options:
        out["long_audio_threshold_seconds"] = _as_int(
            options["long_audio_threshold_seconds"],
            "long_audio_threshold_seconds",
            minimum=0,
        )
    if "chunk_seconds" in options:
        out["chunk_seconds"] = _as_int(options["chunk_seconds"], "chunk_seconds", minimum=1)
    if "chunk_overlap_seconds" in options:
        out["chunk_overlap_seconds"] = _as_int(
            options["chunk_overlap_seconds"], "chunk_overlap_seconds", minimum=0
        )
    if "prefer_silence_chunks" in options:
        out["prefer_silence_chunks"] = _as_bool(
            options["prefer_silence_chunks"], "prefer_silence_chunks"
        )
    if "chunk_silence_search_seconds" in options:
        out["chunk_silence_search_seconds"] = _as_int(
            options["chunk_silence_search_seconds"],
            "chunk_silence_search_seconds",
            minimum=0,
        )
    if "max_context" in options:
        out["max_context"] = _as_int(options["max_context"], "max_context")
    if "suppress_nst" in options:
        out["suppress_nst"] = _as_bool(options["suppress_nst"], "suppress_nst")

    # Mídia
    if "asr_audio_preprocess" in options:
        raw_p = _as_str(options["asr_audio_preprocess"], "asr_audio_preprocess").strip().lower()
        if raw_p not in VALID_ASR_PREPROCESS:
            raise JobOptionsError(
                f"Opção 'asr_audio_preprocess' inválida: {raw_p!r}. Valores aceitos: {sorted(VALID_ASR_PREPROCESS)}"
            )
        out["asr_audio_preprocess"] = raw_p

    for bfield in ("keep_audio", "keep_video", "video_best_quality", "audio_best_quality", "streaming"):
        if bfield in options:
            out[bfield] = _as_bool(options[bfield], bfield)

    if "video_max_height" in options:
        out["video_max_height"] = _as_optional_int(
            options["video_max_height"], "video_max_height", minimum=144
        )

    # Sessão
    if "cookie_source" in options:
        cs = _as_str(options["cookie_source"], "cookie_source").strip().lower() or "none"
        if cs not in ("none", "file", "browser"):
            raise JobOptionsError(
                f"Opção 'cookie_source' inválida: {cs!r}. Valores aceitos: 'none', 'file', 'browser'."
            )
        out["cookie_source"] = cs

    if "browser_name" in options:
        bn = _as_optional_str(options["browser_name"], "browser_name")
        if bn is not None:
            bn = bn.lower()
            if bn not in BROWSERS:
                raise JobOptionsError(
                    f"Navegador sem suporte: {bn!r}. Valores aceitos: {sorted(BROWSERS)}"
                )
        out["browser_name"] = bn

    if "cookie_path" in options:
        out["cookie_path"] = _as_optional_str(options["cookie_path"], "cookie_path")

    # A referência que não está em uso não fica gravada no trabalho.
    if out.get("cookie_source") == "browser":
        if not out.get("browser_name"):
            raise JobOptionsError("Opção 'browser_name' é obrigatória quando 'cookie_source' é 'browser'.")
        out["cookie_path"] = None
    elif out.get("browser_name"):
        if "cookie_source" not in out:
            raise JobOptionsError("Opção 'browser_name' exige 'cookie_source' igual a 'browser'.")
        out["browser_name"] = None
    if out.get("cookie_source") == "file" and not out.get("cookie_path"):
        raise JobOptionsError("Opção 'cookie_path' é obrigatória quando 'cookie_source' é 'file'.")

    # Destino
    if "output_dir" in options:
        out["output_dir"] = _as_str(options["output_dir"], "output_dir").strip()

    return out


def _int_setting(settings: Dict[str, Optional[str]], key: str, default: int) -> int:
    raw = settings.get(key)
    try:
        return int(raw) if raw is not None and str(raw).strip() != "" else default
    except (TypeError, ValueError):
        return default


def snapshot_global_options(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Capture the effective global settings as a validated contract_version=2 options dict.

    Conversion of global `whisper_use_gpu`:
      - "1" -> device="auto", device_required=False (uses GPU and may retry once on CPU on GPU error,
               preserving existing behavior while allowing explicit device_required=True per job).
      - other -> device="cpu", device_required=False.
    """
    from database import get_setting

    keys = (
        "whisper_language",
        "whisper_model",
        "whisper_use_gpu",
        "whisper_threads",
        "whisper_beam_size",
        "whisper_best_of",
        "whisper_vad_enabled",
        "whisper_vad_model",
        "whisper_long_audio_threshold_seconds",
        "whisper_chunk_seconds",
        "whisper_chunk_overlap_seconds",
        "whisper_prefer_silence_chunks",
        "whisper_chunk_silence_search_seconds",
        "whisper_max_context",
        "whisper_suppress_nst",
        "asr_audio_preprocess",
        "keep_audio",
        "keep_video",
        "video_download_best_quality",
        "audio_download_best_quality",
        "use_streaming_pipeline",
        "cookies_path",
        "output_dir",
    )
    settings = {k: get_setting(k) for k in keys}

    model_path = (settings.get("whisper_model") or "").strip()
    model_size, model_mtime = stat_model_file(model_path)

    cookie_path = _configured_cookies(settings.get("cookies_path"))
    cookie_source = "file" if cookie_path else "none"

    chunk_threshold = _int_setting(settings, "whisper_long_audio_threshold_seconds", 600)
    chunk_seconds = _int_setting(settings, "whisper_chunk_seconds", 300)
    if chunk_threshold == 3600 and chunk_seconds == 1800:
        chunk_threshold, chunk_seconds = 600, 300

    use_gpu = settings.get("whisper_use_gpu") == "1"
    asr_preset = normalize_asr_preprocess_preset(settings.get("asr_audio_preprocess"))

    base: Dict[str, Any] = {
        # Texto
        "text_source": "whisper",
        "caption_language": None,
        "on_duplicate": "ask",
        # Whisper
        "language": (settings.get("whisper_language") or "pt").strip() or "pt",
        "model_path": model_path,
        "model_size": model_size,
        "model_mtime": model_mtime,
        "device": "auto" if use_gpu else "cpu",
        "device_required": False,
        "threads": _int_setting(settings, "whisper_threads", 0),
        "beam_size": max(1, _int_setting(settings, "whisper_beam_size", 1)),
        "best_of": max(1, _int_setting(settings, "whisper_best_of", 1)),
        "vad_enabled": settings.get("whisper_vad_enabled") != "0",
        "vad_model": (settings.get("whisper_vad_model") or "").strip(),
        "long_audio_threshold_seconds": max(0, chunk_threshold),
        "chunk_seconds": max(1, chunk_seconds),
        "chunk_overlap_seconds": max(0, _int_setting(settings, "whisper_chunk_overlap_seconds", 5)),
        "prefer_silence_chunks": settings.get("whisper_prefer_silence_chunks") != "0",
        "chunk_silence_search_seconds": max(
            0, _int_setting(settings, "whisper_chunk_silence_search_seconds", 15)
        ),
        "max_context": _int_setting(settings, "whisper_max_context", 0),
        "suppress_nst": settings.get("whisper_suppress_nst") != "0",
        # Mídia
        "asr_audio_preprocess": asr_preset,
        "keep_audio": settings.get("keep_audio") == "1",
        "keep_video": settings.get("keep_video") == "1",
        "video_max_height": None,
        "video_best_quality": settings.get("video_download_best_quality") == "1",
        "audio_best_quality": settings.get("audio_download_best_quality") == "1",
        "streaming": settings.get("use_streaming_pipeline") == "1",
        # Sessão
        "cookie_source": cookie_source,
        "cookie_path": cookie_path,
        "browser_name": None,
        # Destino
        "output_dir": (settings.get("output_dir") or "").strip(),
    }

    if overrides:
        # Validate overrides first so unknown keys or unsupported values fail immediately
        validated_overrides = validate_transcribe_options(overrides)
        base.update(validated_overrides)
        # If model_path was overridden without explicit model_size/model_mtime, refresh file metadata
        if "model_path" in validated_overrides and "model_size" not in validated_overrides:
            ms, mm = stat_model_file(base["model_path"])
            base["model_size"] = ms
            base["model_mtime"] = mm
        if base.get("cookie_source") == "none":
            base["cookie_path"] = None

    return validate_transcribe_options(base)


def _configured_cookies(setting: Optional[str]) -> Optional[str]:
    """Arquivo de cookies das configurações ou, sem ele, ``cookies.txt`` na pasta atual."""
    configured = (setting or "").strip()
    if configured:
        return configured
    fallback = Path.cwd() / "cookies.txt"
    return str(fallback.resolve()) if fallback.is_file() else None


def cookie_reference(overrides: Dict[str, Any]) -> Optional[str]:
    """Sessão que o trabalho com estas opções vai usar, no formato de ``apply_cookies``.

    Serve para consultar o link antes de criar o trabalho.
    """
    source = overrides.get("cookie_source")
    if source == "browser":
        return f"browser:{overrides['browser_name']}"
    if source == "none":
        return None
    from database import get_setting
    return overrides.get("cookie_path") or _configured_cookies(get_setting("cookies_path"))


def has_complete_v2_options(options: Optional[Dict[str, Any]]) -> bool:
    """True if options contains a complete contract_version=2 snapshot."""
    if not isinstance(options, dict):
        return False
    required = {
        "text_source",
        "on_duplicate",
        "language",
        "model_path",
        "device",
        "device_required",
        "asr_audio_preprocess",
        "keep_audio",
        "keep_video",
        "streaming",
        "cookie_source",
        "output_dir",
    }
    return required.issubset(options.keys())


def sanitize_options_for_display(options: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a copy of options safe for CLI/API responses and logs (never exposes cookie_path)."""
    if not isinstance(options, dict):
        return options
    clean = dict(options)
    for key in SENSITIVE_OPTION_KEYS:
        clean.pop(key, None)
    return clean


def is_gpu_failure_error(error_message: Optional[str]) -> bool:
    """Return True if an error message from whisper.cpp indicates a GPU/backend failure
    (as opposed to media corruption, missing model, or user cancellation)."""
    if not error_message:
        return False
    low = str(error_message).lower()
    if "cancel" not in low and any(m in low for m in ("cudamalloc failed", "gpu indispon")):
        return True  # o rastro da queda pode citar "no such file" sem relação com a mídia
    # Explicitly exclude media, model, or cancellation errors
    non_gpu_markers = (
        "cancel",
        "modelo",
        "model not found",
        "failed to open",
        "failed to load model",
        "invalid wav",
        "failed to read wav",
        "no such file",
        "arquivo de audio",
        "arquivo de áudio",
        "corrompido",
    )
    if any(m in low for m in non_gpu_markers):
        return False
    gpu_markers = (
        "cuda",
        "cublas",
        "cudnn",
        "vulkan",
        "opencl",
        "metal",
        "ggml_cuda",
        "ggml_backend_cuda",
        "out of memory",
        "oom",
        "gpu",
        "device",
        "vram",
        "hip error",
        "rocm",
    )
    return any(m in low for m in gpu_markers)


# ===========================================================================
# Conversion job options (contract sections 4 & 9; QT-05B simple mode)
# ===========================================================================

VALID_CONVERT_PROFILES = frozenset({"mp4", "mkv", "webm", "mp3", "m4a", "wav", "flac", "remux"})
VALID_CONVERT_ON_COLLISION = frozenset({"rename", "fail"})
VALID_CONVERT_REMUX_CONTAINERS = frozenset({"mp4", "mkv", "webm", "mov", "m4a", "mp3", "wav", "flac"})

ALLOWED_CONVERT_OPTION_KEYS = frozenset(
    {
        "profile",
        "target_container",
        "output_dir",
        "output_name",
        "on_collision",
        "allow_reencode",
        "audio_stream_index",
        "video_stream_index",
        "confirm_discard_streams",
    }
)

ADVANCED_CONVERT_OPTION_KEYS = frozenset(
    {
        "video_codec",
        "audio_codec",
        "crf",
        "bitrate",
        "video_bitrate",
        "audio_bitrate",
        "preset",
        "resolution",
        "scale",
        "width",
        "height",
        "fps",
        "hwaccel",
        "hardware_accel",
        "gpu",
        "normalize",
        "loudnorm",
        "extract_subtitles",
        "subtitle_codec",
        "subtitles",
        "trim_start",
        "trim_end",
        "start_time",
        "end_time",
        "two_pass",
        "custom_args",
        "ffmpeg_args",
    }
)


def validate_convert_options(options: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize simple-mode conversion options (QT-05B).

    - Rejects advanced / out-of-scope options with a clear explanation (QT-05D).
    - Rejects unknown keys.
    - Enforces on_collision in {'rename', 'fail'} (NEVER overwrite).
    """
    if not isinstance(options, dict):
        raise JobOptionsError("Opções de conversão devem ser um dicionário.")

    advanced_used = sorted(set(options.keys()) & ADVANCED_CONVERT_OPTION_KEYS)
    if advanced_used:
        raise JobOptionsError(
            f"Opção(ões) avançada(s) não disponível(is) no modo simples (reservada(s) para QT-05D): "
            f"{', '.join(advanced_used)}"
        )

    unknown = sorted(set(options.keys()) - ALLOWED_CONVERT_OPTION_KEYS)
    if unknown:
        raise JobOptionsError(
            f"Opção(ões) de conversão desconhecida(s): {', '.join(unknown)}"
        )

    profile = _as_str(options.get("profile"), "profile").strip().lower()
    if not profile or profile not in VALID_CONVERT_PROFILES:
        raise JobOptionsError(
            f"Perfil de conversão inválido: {profile!r}. "
            f"Perfis aceitos: {sorted(VALID_CONVERT_PROFILES)}"
        )

    out: Dict[str, Any] = {"profile": profile}

    if "target_container" in options and options["target_container"] is not None:
        tc = _as_str(options["target_container"], "target_container").strip().lower().lstrip(".")
        if tc and tc not in VALID_CONVERT_REMUX_CONTAINERS:
            raise JobOptionsError(
                f"Contêiner de destino inválido: {tc!r}. "
                f"Valores aceitos: {sorted(VALID_CONVERT_REMUX_CONTAINERS)}"
            )
        out["target_container"] = tc or None
    else:
        out["target_container"] = None

    if "output_dir" in options:
        out["output_dir"] = _as_str(options["output_dir"], "output_dir").strip()
    else:
        out["output_dir"] = ""

    if "output_name" in options and options["output_name"] is not None:
        name = _as_str(options["output_name"], "output_name").strip()
        if name and ("/" in name or "\\" in name or name in (".", "..")):
            raise JobOptionsError(
                f"Opção 'output_name' deve ser apenas o nome do arquivo, sem pastas: {name!r}"
            )
        out["output_name"] = name or None
    else:
        out["output_name"] = None

    if "on_collision" in options and options["on_collision"] is not None:
        oc = _as_str(options["on_collision"], "on_collision").strip().lower()
        if oc not in VALID_CONVERT_ON_COLLISION:
            raise JobOptionsError(
                f"Opção 'on_collision' inválida: {oc!r}. Valores aceitos: 'rename', 'fail' (sobrescrita proibida)."
            )
        out["on_collision"] = oc
    else:
        out["on_collision"] = "rename"

    if "allow_reencode" in options and options["allow_reencode"] is not None:
        out["allow_reencode"] = _as_bool(options["allow_reencode"], "allow_reencode")
    else:
        # Default: False for explicit remux; False unless explicitly requested,
        # OR callers pass allow_reencode=True when transcoding is desired.
        out["allow_reencode"] = False

    if "audio_stream_index" in options:
        out["audio_stream_index"] = _as_optional_int(
            options["audio_stream_index"], "audio_stream_index", minimum=0
        )
    else:
        out["audio_stream_index"] = None

    if "video_stream_index" in options:
        out["video_stream_index"] = _as_optional_int(
            options["video_stream_index"], "video_stream_index", minimum=0
        )
    else:
        out["video_stream_index"] = None

    if "confirm_discard_streams" in options and options["confirm_discard_streams"] is not None:
        out["confirm_discard_streams"] = _as_bool(
            options["confirm_discard_streams"], "confirm_discard_streams"
        )
    else:
        out["confirm_discard_streams"] = False

    return out


def snapshot_convert_options(options: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and freeze conversion options at enqueue time (contract section 4)."""
    from config import Config
    from database import get_setting

    validated = validate_convert_options(dict(options or {}))
    if not validated.get("output_dir"):
        configured = (get_setting("output_dir") or "").strip()
        validated["output_dir"] = configured or str(Config().output_dir)
    return validate_convert_options(validated)
