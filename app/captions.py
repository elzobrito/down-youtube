"""Toolkit-agnostic captions service (QT-04C; L-01, L-02; contract sections 4 & 8).

Never imports tkinter, PySide6, Whisper, Ollama, or RAG.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.captions import (
    TEXT_SOURCE_CAPTION_ONLY,
    TEXT_SOURCE_COMPARE,
    TEXT_SOURCE_PREFER_ANY,
    TEXT_SOURCE_PREFER_AUTHOR,
    TEXT_SOURCE_WHISPER,
    VALID_TEXT_SOURCES,
    CaptionFetchOutcome,
    CaptionResult,
    CaptionValidationError,
    fetch_and_validate_caption,
    language_base,
    language_matches,
    normalize_language_code,
    parse_caption_content,
    validate_caption_segments,
)

# Five choices per item (L-01 / PLAN section B)
TEXT_SOURCE_OPTIONS: Tuple[Tuple[str, str, str], ...] = (
    (
        TEXT_SOURCE_WHISPER,
        "Sempre transcrever com Whisper",
        "Transcreve o áudio com o Whisper, mesmo quando houver legenda.",
    ),
    (
        TEXT_SOURCE_PREFER_AUTHOR,
        "Preferir legenda do autor",
        "Usa a legenda publicada no idioma pedido; se faltar ou for inválida, usa o Whisper.",
    ),
    (
        TEXT_SOURCE_PREFER_ANY,
        "Preferir legenda disponível",
        "Tenta a legenda publicada, depois a automática e, por fim, o Whisper.",
    ),
    (
        TEXT_SOURCE_CAPTION_ONLY,
        "Somente legenda",
        "Usa apenas legenda válida (publicada ou automática); sem legenda, pula sem usar o Whisper.",
    ),
    (
        TEXT_SOURCE_COMPARE,
        "Comparar",
        "Guarda a legenda e a transcrição do Whisper separadamente para escolher a ativa.",
    ),
)


@dataclass
class CaptionResolution:
    """Decision returned to the transcription worker for a single item."""

    text_source: str
    found: bool = False
    caption: Optional[CaptionResult] = None
    video_info: Dict[str, Any] = field(default_factory=dict)
    should_run_whisper: bool = True
    skip_no_caption: bool = False
    compare_mode: bool = False
    cancelled: bool = False
    reason: str = ""


def resolve_caption_for_url(
    url: str,
    *,
    text_source: str = TEXT_SOURCE_WHISPER,
    caption_language: Optional[str] = None,
    whisper_language: Optional[str] = None,
    cookies_path: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    logger: Optional[Callable[[str], None]] = None,
    fetcher: Callable[..., CaptionFetchOutcome] = fetch_and_validate_caption,
) -> CaptionResolution:
    """Apply the L-01 policy for `text_source` on a remote URL without downloading media."""
    mode = str(text_source or TEXT_SOURCE_WHISPER).strip().lower()
    if mode not in VALID_TEXT_SOURCES:
        raise ValueError(f"text_source inválido: {text_source!r}")

    if mode == TEXT_SOURCE_WHISPER:
        return CaptionResolution(text_source=mode, should_run_whisper=True)

    requested_lang = normalize_language_code(caption_language) or normalize_language_code(whisper_language) or "auto"
    allow_author = True
    allow_auto = mode in (TEXT_SOURCE_PREFER_ANY, TEXT_SOURCE_CAPTION_ONLY, TEXT_SOURCE_COMPARE)

    outcome = fetcher(
        url,
        requested_language=requested_lang,
        allow_author=allow_author,
        allow_auto=allow_auto,
        cookies_path=cookies_path,
        cancel_check=cancel_check,
        logger=logger,
    )

    if outcome.cancelled:
        return CaptionResolution(
            text_source=mode,
            video_info=outcome.video_info,
            should_run_whisper=False,
            cancelled=True,
            reason=outcome.reason or "Cancelado pelo usuário.",
        )

    if outcome.caption is not None:
        if mode == TEXT_SOURCE_COMPARE:
            return CaptionResolution(
                text_source=mode,
                found=True,
                caption=outcome.caption,
                video_info=outcome.video_info,
                should_run_whisper=True,
                compare_mode=True,
            )
        return CaptionResolution(
            text_source=mode,
            found=True,
            caption=outcome.caption,
            video_info=outcome.video_info,
            should_run_whisper=False,
        )

    # No valid caption found
    reason = outcome.reason or "Nenhuma legenda válida disponível no idioma solicitado."
    if mode == TEXT_SOURCE_CAPTION_ONLY:
        return CaptionResolution(
            text_source=mode,
            found=False,
            video_info=outcome.video_info,
            should_run_whisper=False,
            skip_no_caption=True,
            reason=reason,
        )

    return CaptionResolution(
        text_source=mode,
        found=False,
        video_info=outcome.video_info,
        should_run_whisper=True,
        compare_mode=(mode == TEXT_SOURCE_COMPARE),
        reason=reason,
    )


def paragraphs(segments: List[Dict[str, Any]], *, words: int = 70, pause: float = 2.0) -> str:
    """The same words in readable blocks: a caption is stored as one long line."""
    blocks: List[List[str]] = [[]]
    size, end = 0, None
    for segment in segments:
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        waited = end is not None and segment["start"] - end >= pause
        ended = size >= words and blocks[-1][-1][-1] in ".?!…"
        if blocks[-1] and (waited or ended or size >= 2 * words):
            blocks.append([])
            size = 0
        blocks[-1].append(text)
        size += len(text.split())
        end = segment["end"]
    return "\n\n".join(" ".join(block) for block in blocks if block)


class CaptionUnavailableError(RuntimeError):
    """`absent`: the site answered that the video has no caption of this kind."""

    def __init__(self, reason: str, absent: bool = False):
        super().__init__(reason)
        self.absent = absent


def add_caption_version(
    transcription_id: int,
    source_kind: str,
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
    fetcher: Callable[..., CaptionFetchOutcome] = fetch_and_validate_caption,
) -> Optional[Dict[str, Any]]:
    """Fetch one kind of caption for a stored transcription and keep it as another version of it.

    Nothing is transcribed, no media is downloaded and the version in use stays the same. The language
    of the text is tried first, then the one spoken in the video. None when cancelled.
    """
    from app.job_options import cookie_reference
    from app.library import get_transcription_detail
    from database import add_alternative_transcription

    if source_kind not in ("caption_author", "caption_auto"):
        raise ValueError(f"Origem inválida: {source_kind!r}")
    detail = get_transcription_detail(transcription_id)
    if not detail:
        raise ValueError("A transcrição não está mais disponível.")
    url = str(detail.get("video_url") or "")
    if not url.startswith(("http://", "https://")):
        raise CaptionUnavailableError("Só vídeos da internet têm legenda publicada.", True)

    def fetch(language):
        return fetcher(
            url,
            requested_language=language,
            allow_author=source_kind == "caption_author",
            allow_auto=source_kind == "caption_auto",
            cookies_path=cookie_reference({}),
            cancel_check=cancel_check,
        )

    language = detail.get("language_code") or "auto"
    outcome = fetch(language)
    spoken = normalize_language_code(outcome.video_info.get("language"))
    if outcome.caption is None and not outcome.cancelled and not outcome.absent and outcome.video_info:
        other = spoken if spoken and not language_matches(language, spoken) else "auto"
        # An automatic caption in any other language would only be a machine translation.
        if other != language and (other != "auto" or source_kind == "caption_author"):
            again = fetch(other)
            outcome = again if again.caption or again.cancelled else outcome
    if outcome.cancelled or (cancel_check and cancel_check()):
        return None
    caption = outcome.caption
    if caption is None:
        raise CaptionUnavailableError(outcome.reason, outcome.absent)
    translated = source_kind == "caption_auto" and spoken and not language_matches(spoken, caption.source_language)
    version, group, created = add_alternative_transcription(
        transcription_id, caption.text, caption.segments, source_kind=source_kind,
        language=caption.source_language, source_language=spoken if translated else None,
    )
    return {"id": version, "comparison_group": group, "created": created}


def format_segments_as_srt(segments: List[Dict[str, Any]]) -> str:
    """Format caption/transcription segments as SRT for export verification."""
    lines: List[str] = []
    for idx, seg in enumerate(segments, 1):
        start = _fmt_srt_ts(float(seg["start"]))
        end = _fmt_srt_ts(float(seg["end"]))
        text = str(seg.get("text") or "").strip()
        lines.append(f"{idx}\n{start} --> {end}\n{text}\n")
    return "\n".join(lines)


def format_segments_as_vtt(segments: List[Dict[str, Any]]) -> str:
    """Format caption/transcription segments as WebVTT for export verification."""
    lines: List[str] = ["WEBVTT", ""]
    for seg in segments:
        start = _fmt_vtt_ts(float(seg["start"]))
        end = _fmt_vtt_ts(float(seg["end"]))
        text = str(seg.get("text") or "").strip()
        lines.append(f"{start} --> {end}\n{text}\n")
    return "\n".join(lines)


def _fmt_srt_ts(seconds: float) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def _fmt_vtt_ts(seconds: float) -> str:
    return _fmt_srt_ts(seconds).replace(",", ".")


__all__ = [
    "TEXT_SOURCE_WHISPER",
    "TEXT_SOURCE_PREFER_AUTHOR",
    "TEXT_SOURCE_PREFER_ANY",
    "TEXT_SOURCE_CAPTION_ONLY",
    "TEXT_SOURCE_COMPARE",
    "VALID_TEXT_SOURCES",
    "TEXT_SOURCE_OPTIONS",
    "CaptionFetchOutcome",
    "CaptionResolution",
    "CaptionResult",
    "CaptionUnavailableError",
    "CaptionValidationError",
    "add_caption_version",
    "fetch_and_validate_caption",
    "format_segments_as_srt",
    "format_segments_as_vtt",
    "language_base",
    "language_matches",
    "normalize_language_code",
    "paragraphs",
    "parse_caption_content",
    "resolve_caption_for_url",
    "validate_caption_segments",
]
