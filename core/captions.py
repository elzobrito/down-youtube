"""Caption parsing, auto-caption deduplication, strict validation, and yt-dlp extraction (QT-04C).

Pure core module: never imports tkinter, PySide6, Whisper, Ollama, or RAG.
"""

from __future__ import annotations

import html
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.download_process import (
    DownloadSubprocessCancelled,
    DownloadSubprocessError,
    apply_cookies,
    run_ytdlp_subprocess,
)

TEXT_SOURCE_WHISPER = "whisper"
TEXT_SOURCE_PREFER_AUTHOR = "prefer_author_caption"
TEXT_SOURCE_PREFER_ANY = "prefer_any_caption"
TEXT_SOURCE_CAPTION_ONLY = "caption_only"
TEXT_SOURCE_COMPARE = "compare"

VALID_TEXT_SOURCES = frozenset(
    {
        TEXT_SOURCE_WHISPER,
        TEXT_SOURCE_PREFER_AUTHOR,
        TEXT_SOURCE_PREFER_ANY,
        TEXT_SOURCE_CAPTION_ONLY,
        TEXT_SOURCE_COMPARE,
    }
)

_LANGUAGE_ALIASES: Dict[str, str] = {
    "portuguese": "pt",
    "portugues": "pt",
    "português": "pt",
    "pt-br": "pt-br",
    "pt_br": "pt-br",
    "pt-pt": "pt-pt",
    "pt_pt": "pt-pt",
    "english": "en",
    "ingles": "en",
    "inglês": "en",
    "spanish": "es",
    "espanhol": "es",
    "french": "fr",
    "frances": "fr",
    "francês": "fr",
    "german": "de",
    "alemao": "de",
    "alemão": "de",
    "italian": "it",
    "italiano": "it",
    "japanese": "ja",
    "japones": "ja",
    "japonês": "ja",
    "chinese": "zh",
    "chines": "zh",
    "chinês": "zh",
    "russian": "ru",
    "russo": "ru",
    "korean": "ko",
    "coreano": "ko",
    "auto": "auto",
}

_VTT_TIME_RE = re.compile(
    r"^\s*(?:(\d+):)?([0-5]?\d):([0-5]\d)[.,](\d{1,3})\s*-->\s*(?:(\d+):)?([0-5]?\d):([0-5]\d)[.,](\d{1,3})(?!\S)"
)
_BLOCK_RE = re.compile(r"(?:WEBVTT|NOTE)(?:\s|$)|(?:STYLE|REGION)$")
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_ALNUM_RE = re.compile(r"[\w]", re.UNICODE)
_ROLLING_GAP_SECONDS = 0.5
_ROLLING_HOLD_SECONDS = 0.5


class CaptionValidationError(ValueError):
    """Raised when a caption track fails text, timing, or language validation."""


@dataclass
class CaptionResult:
    """Validated caption payload ready to be stored as a transcription."""

    source_kind: str  # "caption_author" | "caption_auto"
    source_language: str
    text: str
    segments: List[Dict[str, Any]]
    video_info: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CaptionFetchOutcome:
    """Outcome of attempting to fetch and validate captions for a URL."""

    caption: Optional[CaptionResult] = None
    video_info: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    cancelled: bool = False
    absent: bool = False  # the site answered: no caption of the allowed kinds, in any language


def normalize_language_code(raw: Optional[str]) -> str:
    """Normalize language names/tags to lowercase BCP-47-like codes (e.g. 'Portuguese' -> 'pt', 'pt_BR' -> 'pt-br')."""
    if not raw:
        return ""
    cleaned = str(raw).strip().lower().replace("_", "-")
    if not cleaned:
        return ""
    if cleaned in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[cleaned]
    return cleaned


def language_base(code: Optional[str]) -> str:
    """Return the primary language subtag (e.g. 'pt-br' -> 'pt')."""
    norm = normalize_language_code(code)
    if not norm:
        return ""
    return norm.split("-", 1)[0]


def language_matches(requested: Optional[str], actual: Optional[str]) -> bool:
    """True when `actual` satisfies `requested` (exact or same primary subtag; 'auto'/empty accepts any non-empty)."""
    req = normalize_language_code(requested)
    act = normalize_language_code(actual)
    if not act:
        return False
    if not req or req == "auto":
        return True
    if req == act:
        return True
    # 'pt' matches 'pt-br'; 'pt-br' matches 'pt' or 'pt-br', but 'pt-br' does NOT match 'en'
    req_base = language_base(req)
    act_base = language_base(act)
    if req_base != act_base:
        return False
    # If both specify distinct regions (e.g. pt-br vs pt-pt), still same primary language unless exact match preferred;
    # wait: 'pt-br' requested and only 'pt' or 'pt-pt' available -> same language 'pt'
    return True


def select_best_language_key(available_keys: Sequence[str], requested: Optional[str]) -> List[str]:
    """Return matching keys from `available_keys` ordered from best match to fallback.

    An automatic track named "pt-orig" is what the site heard. When the video was dubbed by AI, plain "pt"
    may be the English dubbing translated back, so the original always comes first.
    """
    req = normalize_language_code(requested)
    req_base = language_base(req)
    scored: List[Tuple[int, str]] = []
    for key in available_keys:
        norm = normalize_language_code(key)
        if not norm:
            continue
        if not req or req == "auto":
            # Prefer original/pt/en deterministically
            prio = 0 if norm in ("pt-br", "pt", "pt-orig") else (1 if norm.startswith("en") else 2)
            scored.append((2 * prio + (not norm.endswith("-orig")), key))
            continue
        if not language_matches(req, norm):
            continue
        if norm == f"{req_base}-orig":
            prio = 0
        elif norm == req:
            prio = 1
        elif norm == req_base:
            prio = 2
        else:
            prio = 3
        scored.append((prio, key))
    scored.sort(key=lambda pair: (pair[0], pair[1]))
    return [k for _, k in scored]


def _ts_to_seconds(hours: Optional[str], mins: str, secs: str, ms: str) -> float:
    h = int(hours) if hours else 0
    m = int(mins)
    s = int(secs)
    frac = int(ms.ljust(3, "0")[:3]) / 1000.0
    return round(h * 3600.0 + m * 60.0 + s + frac, 3)


def _clean_caption_line(line: str) -> str:
    no_tags = _TAG_RE.sub("", line)
    unescaped = html.unescape(no_tags)
    return _SPACE_RE.sub(" ", unescaped).strip()


def parse_vtt_or_srt(raw_text: str) -> List[Dict[str, Any]]:
    """Parse WebVTT or SRT into raw cue segments preserving original timestamps for validation.

    A track is used whole or not at all: anything that would be dropped (a broken time line,
    speech outside a cue) raises CaptionValidationError instead of leaving a partial text.
    """
    if not raw_text or not raw_text.strip():
        return []

    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = text.split("\n")
    lines = [line.strip() for line in raw_lines]
    segments: List[Dict[str, Any]] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if not line:
            i += 1
            continue
        next_is_time = i + 1 < n and "-->" in lines[i + 1]
        if _BLOCK_RE.match(line) and not next_is_time:
            # WEBVTT header / NOTE / STYLE / REGION: up to the blank line, or to a cue glued to it
            i += 1
            while i < n and lines[i] and "-->" not in lines[i]:
                i += 1
            continue
        if "-->" not in line:
            if next_is_time or line.isdigit():
                i += 1  # cue index (SRT) or identifier (VTT)
                continue
            raise CaptionValidationError(f"Texto fora de um trecho na linha {i + 1}.")
        m = _VTT_TIME_RE.match(line)
        if not m:
            raise CaptionValidationError(f"Marca de tempo inválida na linha {i + 1}.")
        start = _ts_to_seconds(m.group(1), m.group(2), m.group(3), m.group(4))
        end = _ts_to_seconds(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1
        cue_lines: List[str] = []
        while i < n:
            if not lines[i]:
                # YouTube shows an empty row as a line with a space: only a truly empty line
                # ends the cue, or a blank one right before the next cue.
                after = lines[i + 1:i + 3]
                if not raw_lines[i] or any("-->" in ln for ln in after):
                    break
                i += 1
                continue
            if "-->" in lines[i]:
                raise CaptionValidationError(f"Trechos sem separação na linha {i + 1}.")
            cleaned = _clean_caption_line(lines[i])
            if cleaned:
                cue_lines.append(cleaned)
            i += 1
        cue_text = "\n".join(cue_lines).strip()
        if cue_text:
            segments.append({"start": start, "end": end, "text": cue_text})
    return segments


def parse_json3(raw_text: str) -> List[Dict[str, Any]]:
    """Parse YouTube json3 subtitle payload into raw cue segments."""
    try:
        payload = json.loads(raw_text)
    except (TypeError, ValueError):
        return []
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return []
    segments: List[Dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        t_start_ms = ev.get("tStartMs")
        d_dur_ms = ev.get("dDurationMs")
        segs = ev.get("segs")
        if not isinstance(segs, list):
            continue
        pieces = []
        for s in segs:
            if isinstance(s, dict) and s.get("utf8"):
                pieces.append(str(s["utf8"]))
        raw_chunk = "".join(pieces)
        cleaned_lines = [_clean_caption_line(ln) for ln in raw_chunk.split("\n")]
        cleaned_lines = [ln for ln in cleaned_lines if ln]
        if not cleaned_lines:
            continue
        try:
            start = round(float(t_start_ms) / 1000.0, 3)
            dur = float(d_dur_ms) / 1000.0 if d_dur_ms is not None else 0.0
        except (TypeError, ValueError) as exc:
            raise CaptionValidationError("Tempo inválido em um trecho da legenda.") from exc
        end = round(start + dur, 3) if dur > 0 else start
        segments.append({"start": start, "end": end, "text": "\n".join(cleaned_lines)})
    return segments


def parse_caption_content(raw_text: str, fmt: str = "vtt") -> List[Dict[str, Any]]:
    """Parse raw caption text according to format ('vtt', 'srt', 'json3')."""
    low = (fmt or "vtt").strip().lower()
    if low == "json3":
        return parse_json3(raw_text)
    return parse_vtt_or_srt(raw_text)


def _norm_compare(line: str) -> str:
    return _SPACE_RE.sub(" ", line).strip().lower()


def deduplicate_auto_segments(segments: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Remove rolling-line repetitions typical of YouTube automatic captions (contract section 8 item 7).

    Rolling shows again, at the top of a cue, the last lines of the cue right before it. Only that
    is removed: the same words after a pause, or anywhere else, were spoken again.
    """
    cleaned: List[Dict[str, Any]] = []
    shown: List[str] = []  # lines of the previous cue, as displayed
    shown_until = -math.inf

    for seg in segments:
        lines = [ln.strip() for ln in str(seg.get("text") or "").split("\n") if ln.strip()]
        if not lines:
            continue
        start, end = float(seg["start"]), float(seg["end"])
        norm = [_norm_compare(ln) for ln in lines]
        kept = lines
        if start - shown_until <= _ROLLING_GAP_SECONDS:
            repeated = next((k for k in range(min(len(shown), len(norm)), 0, -1) if shown[-k:] == norm[:k]), 0)
            if repeated == len(norm) == len(shown) and end - start > _ROLLING_HOLD_SECONDS:
                repeated = 0  # a whole cue again, for as long as speech takes
            kept = lines[repeated:]
            if not repeated and " " in shown[-1] and norm[0].startswith(shown[-1] + " "):
                # The same line growing word by word
                kept = [" ".join(lines[0].split()[len(shown[-1].split()):]), *lines[1:]]
        shown, shown_until = norm, end
        if kept:
            cleaned.append({"start": start, "end": end, "text": _SPACE_RE.sub(" ", " ".join(kept)).strip()})

    return cleaned


def validate_caption_segments(
    segments: Sequence[Dict[str, Any]],
    *,
    requested_language: Optional[str],
    actual_language: Optional[str],
    is_auto: bool = False,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Validate caption language, strictly valid/non-decreasing timings, and non-empty text.

    Raises CaptionValidationError if invalid — invalid captions are NEVER saved as valid.
    Returns (full_text, normalized_segments).
    """
    if not language_matches(requested_language, actual_language):
        raise CaptionValidationError(
            f"Idioma da legenda ({actual_language or 'desconhecido'}) não corresponde ao solicitado "
            f"({requested_language or 'auto'})."
        )

    if not segments:
        raise CaptionValidationError("Legenda vazia ou sem segmentos utilizáveis.")

    # Validate raw timings BEFORE deduplication so malformed/backwards files are always rejected.
    prev_start: Optional[float] = None
    for idx, seg in enumerate(segments):
        try:
            start = float(seg["start"])
            end = float(seg["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise CaptionValidationError(f"Tempo inválido no segmento #{idx + 1}.") from exc

        if not (math.isfinite(start) and math.isfinite(end)):
            raise CaptionValidationError(f"Tempo não finito no segmento #{idx + 1}.")
        if start < 0.0:
            raise CaptionValidationError(f"Tempo inicial negativo ({start}s) no segmento #{idx + 1}.")
        if end <= start:
            raise CaptionValidationError(
                f"Tempo final ({end}s) deve ser maior que o inicial ({start}s) no segmento #{idx + 1}."
            )
        if prev_start is not None and start < prev_start:
            raise CaptionValidationError(
                f"Tempos não crescentes na legenda: segmento #{idx + 1} inicia em {start}s "
                f"antes do anterior ({prev_start}s)."
            )
        prev_start = start

    if is_auto:
        final_segs = deduplicate_auto_segments(segments)
    else:
        final_segs = []
        for seg in segments:
            txt = _SPACE_RE.sub(" ", str(seg.get("text") or "")).strip()
            if txt:
                final_segs.append(
                    {
                        "start": round(float(seg["start"]), 3),
                        "end": round(float(seg["end"]), 3),
                        "text": txt,
                    }
                )

    if not final_segs:
        raise CaptionValidationError("Legenda não contém texto utilizável após limpeza.")

    full_text = " ".join(seg["text"] for seg in final_segs).strip()
    if not full_text or not _ALNUM_RE.search(full_text):
        raise CaptionValidationError("Legenda não contém texto legível.")

    return full_text, final_segs


def fetch_and_validate_caption(
    url: str,
    *,
    requested_language: Optional[str],
    allow_author: bool = True,
    allow_auto: bool = True,
    cookies_path: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    logger: Optional[Callable[[str], None]] = None,
    timeout_seconds: float = 45.0,
) -> CaptionFetchOutcome:
    """Fetch caption tracks via isolated yt-dlp subprocess WITHOUT downloading media (L-02),
    then parse, clean (if auto), and strictly validate."""
    if cancel_check and cancel_check():
        return CaptionFetchOutcome(cancelled=True, reason="Cancelado pelo usuário.")

    ydl_opts: Dict[str, Any] = {
        "skip_download": True,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "caption_requested_language": normalize_language_code(requested_language) or "auto",
        "caption_allow_author": bool(allow_author),
        "caption_allow_auto": bool(allow_auto),
    }
    apply_cookies(ydl_opts, str(cookies_path) if cookies_path else None)

    try:
        payload = run_ytdlp_subprocess(
            "fetch_captions",
            url,
            ydl_opts,
            download=False,
            retry_without_cookies=True,
            logger=logger,
            cancel_check=cancel_check,
            timeout_seconds=timeout_seconds,
        )
    except DownloadSubprocessCancelled:
        return CaptionFetchOutcome(cancelled=True, reason="Cancelado pelo usuário.")
    except DownloadSubprocessError as exc:
        return CaptionFetchOutcome(reason=f"Não foi possível consultar legendas: {exc}")
    except Exception as exc:
        return CaptionFetchOutcome(reason=f"Erro ao consultar legendas: {exc}")

    if not isinstance(payload, dict):
        return CaptionFetchOutcome(reason="Nenhuma informação de legenda retornada.")

    video_info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    candidates = payload.get("candidates") if isinstance(payload.get("candidates"), list) else []
    if not candidates:
        return CaptionFetchOutcome(
            video_info=video_info,
            reason=str(payload.get("reason") or "Nenhuma legenda disponível no idioma solicitado."),
            absent=bool(video_info) and payload.get("tracks") is False,
        )

    errors: List[str] = []
    for cand in candidates:
        if cancel_check and cancel_check():
            return CaptionFetchOutcome(video_info=video_info, cancelled=True, reason="Cancelado pelo usuário.")
        source_kind = str(cand.get("source_kind") or "")
        if source_kind == "caption_author" and not allow_author:
            continue
        if source_kind == "caption_auto" and not allow_auto:
            continue
        if source_kind not in ("caption_author", "caption_auto"):
            continue
        actual_lang = str(cand.get("language") or "")
        fmt = str(cand.get("ext") or "vtt")
        raw_content = str(cand.get("content") or "")
        try:
            raw_segs = parse_caption_content(raw_content, fmt=fmt)
            full_text, valid_segs = validate_caption_segments(
                raw_segs,
                requested_language=requested_language,
                actual_language=actual_lang,
                is_auto=(source_kind == "caption_auto"),
            )
            return CaptionFetchOutcome(
                caption=CaptionResult(
                    source_kind=source_kind,
                    source_language=normalize_language_code(actual_lang).removesuffix("-orig") or actual_lang,
                    text=full_text,
                    segments=valid_segs,
                    video_info=video_info,
                ),
                video_info=video_info,
            )
        except CaptionValidationError as exc:
            errors.append(f"{source_kind}({actual_lang}): {exc}")

    reason = (
        f"Legenda inválida: {'; '.join(errors)}"
        if errors
        else "Nenhuma legenda válida disponível no idioma solicitado."
    )
    return CaptionFetchOutcome(video_info=video_info, reason=reason)
