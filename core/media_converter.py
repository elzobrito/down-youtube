"""Pure media probing, encoder detection, FFmpeg command building, atomic publication,
output validation, and crash recovery (contract section 9; K-01, K-02).

Never imports tkinter, PySide6, Whisper, yt-dlp, Ollama, or RAG.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid
from array import array
from bisect import bisect_left
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

from utils.runtime_stats import register_child, stop_child, unregister_child

# Duration validation tolerance (contract section 9: up to 0.5 s or 0.5%, whichever is greater).
DURATION_TOLERANCE_MIN_SECONDS = 0.5
DURATION_TOLERANCE_RATIO = 0.005

# Average FPS validation tolerance for CFR video streams (5% or 0.5 fps, whichever is greater).
FPS_TOLERANCE_MIN = 0.5
FPS_TOLERANCE_RATIO = 0.05

# Shortest interval without packets that may count as lost content (see _lost_seconds).
MIN_HOLE_SECONDS = 0.1

TEMP_TOKEN_FILENAME = ".qt_convert_token"
TEMP_DIR_PREFIX = ".qt_convert_tmp_"


class MediaConversionError(RuntimeError):
    """Base error for media conversion failures."""


class ConversionCompatibilityError(MediaConversionError):
    """Raised when source media and requested profile/container/encoders are incompatible."""


class ReencodeRequiredError(ConversionCompatibilityError):
    """Raised when remux (-c copy) cannot satisfy the request and allow_reencode is False."""


class DiscardStreamsConfirmationError(ConversionCompatibilityError):
    """Raised when conversion would discard streams and confirm_discard_streams is False."""

    def __init__(self, message: str, *, discarded_streams: List[Dict[str, Any]]) -> None:
        super().__init__(message)
        self.discarded_streams = list(discarded_streams)


class SameSourceDestinationError(MediaConversionError):
    """Raised when destination resolves to the same real file as source."""


class AtomicPublishUnsupportedError(MediaConversionError):
    """Raised when destination directory does not support atomic non-overwriting publication."""


class DestinationExistsError(MediaConversionError):
    """Raised when destination already exists and on_collision == 'fail'."""


class InsufficientDiskSpaceError(MediaConversionError):
    """Raised when destination lacks sufficient free space before or during conversion."""


class ConversionCancelledError(MediaConversionError):
    """Raised when conversion is cancelled by user/executor."""


# Simple-mode profiles (QT-05B)
SIMPLE_PROFILES: Dict[str, Dict[str, Any]] = {
    "mp4": {
        "id": "mp4",
        "label": "MP4 (H.264 + AAC)",
        "container": "mp4",
        "extension": ".mp4",
        "audio_only": False,
        "video_encoder": "libx264",
        "video_codec_names": ("h264",),
        "audio_encoder": "aac",
        "audio_codec_names": ("aac",),
        "supports_remux": True,
    },
    "mkv": {
        "id": "mkv",
        "label": "MKV (H.264 + AAC)",
        "container": "mkv",
        "extension": ".mkv",
        "audio_only": False,
        "video_encoder": "libx264",
        "video_codec_names": ("h264",),
        "audio_encoder": "aac",
        "audio_codec_names": ("aac",),
        "supports_remux": True,
    },
    "webm": {
        "id": "webm",
        "label": "WebM (VP9 + Opus)",
        "container": "webm",
        "extension": ".webm",
        "audio_only": False,
        "video_encoder": "libvpx-vp9",
        "video_encoder_fallbacks": ("libvpx",),
        "video_codec_names": ("vp9", "vp8"),
        "audio_encoder": "libopus",
        "audio_encoder_fallbacks": ("libvorbis",),
        "audio_codec_names": ("opus", "vorbis"),
        "supports_remux": True,
    },
    "mp3": {
        "id": "mp3",
        "label": "Extrair áudio MP3",
        "container": "mp3",
        "extension": ".mp3",
        "audio_only": True,
        "video_encoder": None,
        "video_codec_names": (),
        "audio_encoder": "libmp3lame",
        "audio_codec_names": ("mp3",),
        "supports_remux": True,
    },
    "m4a": {
        "id": "m4a",
        "label": "Extrair áudio M4A (AAC)",
        "container": "m4a",
        "extension": ".m4a",
        "audio_only": True,
        "video_encoder": None,
        "video_codec_names": (),
        "audio_encoder": "aac",
        "audio_codec_names": ("aac",),
        "supports_remux": True,
    },
    "wav": {
        "id": "wav",
        "label": "Extrair áudio WAV (PCM)",
        "container": "wav",
        "extension": ".wav",
        "audio_only": True,
        "video_encoder": None,
        "video_codec_names": (),
        "audio_encoder": "pcm_s16le",
        "audio_codec_names": ("pcm_s16le",),
        "supports_remux": True,
    },
    "flac": {
        "id": "flac",
        "label": "Extrair áudio FLAC",
        "container": "flac",
        "extension": ".flac",
        "audio_only": True,
        "video_encoder": None,
        "video_codec_names": (),
        "audio_encoder": "flac",
        "audio_codec_names": ("flac",),
        "supports_remux": True,
    },
    "remux": {
        "id": "remux",
        "label": "Trocar contêiner sem recodificar",
        "container": None,
        "extension": None,
        "audio_only": False,
        "video_encoder": None,
        "video_codec_names": (),
        "audio_encoder": None,
        "audio_codec_names": (),
        "supports_remux": True,
    },
}

# Container codec compatibility for remux (-c copy), measured with FFmpeg 8.0.1: the copy succeeds and
# FFprobe reads the same codec back. Left out although FFmpeg writes them: aac/mp3/vorbis in WAV and
# rawvideo in MOV, because the content read back is not the same.
CONTAINER_COMPAT_VIDEO: Dict[str, Set[str]] = {
    "mp4": {"h264", "hevc", "mpeg4", "av1", "vp9", "mpeg2video", "mpeg1video", "mjpeg", "ffv1"},
    "mov": {
        "h264", "hevc", "mpeg4", "prores", "mjpeg", "mpeg2video", "mpeg1video", "ffv1", "theora",
        "msmpeg4v3", "wmv2", "flv1", "h263", "huffyuv",
    },
    "mkv": {
        "h264", "hevc", "vp8", "vp9", "av1", "mpeg4", "mpeg2video", "mpeg1video", "theora", "mjpeg", "ffv1",
        "prores", "msmpeg4v3", "wmv2", "flv1", "h263", "huffyuv", "rawvideo",
    },
    "webm": {"vp8", "vp9", "av1"},
}

_PCM_LE = {"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_f64le"}
_PCM_BE = {"pcm_s16be", "pcm_s24be"}
_PCM_8BIT = {"pcm_u8", "pcm_mulaw", "pcm_alaw"}

CONTAINER_COMPAT_AUDIO: Dict[str, Set[str]] = {
    "mp4": {"aac", "mp3", "ac3", "eac3", "opus", "alac", "vorbis", "flac", "dts"} | _PCM_LE | _PCM_BE,
    "mov": {"aac", "mp3", "mp2", "ac3", "eac3", "alac", "vorbis", "dts"} | _PCM_LE | _PCM_BE | _PCM_8BIT,
    "mkv": {
        "aac", "mp3", "mp2", "opus", "vorbis", "flac", "ac3", "eac3", "alac", "dts", "truehd", "wmav2",
        "adpcm_ms", "adpcm_ima_wav",
    } | _PCM_LE | _PCM_BE | _PCM_8BIT,
    "webm": {"opus", "vorbis"},
    "mp3": {"mp3"},
    "m4a": {"aac", "alac", "ac3"},
    "wav": {"mp2", "ac3", "eac3", "flac", "dts", "wmav2", "adpcm_ms", "adpcm_ima_wav"} | _PCM_LE | _PCM_8BIT,
    "flac": {"flac"},
}

# Codecs most players open in each container. Copying any other one is allowed, with a warning.
CONTAINER_COMMON_CODECS: Dict[str, Set[str]] = {
    "mp4": {"h264", "hevc", "mpeg4", "av1", "vp9", "aac", "mp3", "ac3", "eac3", "opus", "alac", "flac"},
    "mov": {"h264", "hevc", "mpeg4", "prores", "mjpeg", "aac", "mp3", "ac3", "alac"} | _PCM_LE | _PCM_BE,
    "m4a": {"aac", "alac"},
    "wav": _PCM_LE | _PCM_8BIT,
}

CONTAINER_COMPAT_SUBTITLE: Dict[str, Set[str]] = {
    "mkv": {"subrip", "srt", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle", "text"},
    "mp4": {"mov_text"},
    "mov": {"mov_text"},
    "webm": {"webvtt"},
}

# Text subtitle formats that cannot be stream-copied into target container,
# but can be cleanly converted without re-encoding audio/video (R2).
SUBTITLE_CONVERT_TO_CONTAINER: Dict[Tuple[str, str], Tuple[str, str]] = {
    ("mov_text", "mkv"): (
        "srt",
        "Legenda mov_text convertida para SRT (estilo/formatação original de texto perdido).",
    ),
    ("subrip", "mp4"): (
        "mov_text",
        "Legenda SRT convertida para mov_text (estilo/formatação original de texto perdido).",
    ),
    ("srt", "mp4"): (
        "mov_text",
        "Legenda SRT convertida para mov_text (estilo/formatação original de texto perdido).",
    ),
    ("subrip", "mov"): (
        "mov_text",
        "Legenda SRT convertida para mov_text (estilo/formatação original de texto perdido).",
    ),
    ("srt", "mov"): (
        "mov_text",
        "Legenda SRT convertida para mov_text (estilo/formatação original de texto perdido).",
    ),
}

# libopus (RFC 7845 mapping family 1) channel layout rules using aformat=channel_layouts=... (S2).
# 5.0 and 6.1 are accepted by libopus, but FFmpeg 8.0.1 writes their channels in the wrong places.
OPUS_NATIVE_LAYOUTS: Set[str] = {"mono", "stereo", "3.0", "quad", "5.1", "7.1"}
OPUS_LAYOUT_CHANNELS: Dict[str, int] = {
    "mono": 1,
    "stereo": 2,
    "3.0": 3,
    "quad": 4,
    "5.1": 6,
    "7.1": 8,
}
OPUS_LAYOUT_REMAP: Dict[str, str] = {
    "downmix": "stereo",
    "quad(side)": "quad",
    "2.1": "5.1",
    "3.0(back)": "5.1",
    "3.1": "5.1",
    "4.0": "5.1",
    "4.1": "5.1",
    "5.0": "5.1",
    "5.0(side)": "5.1",
    "5.1(side)": "5.1",
    "3.1.2": "5.1",
    "5.1.2": "5.1",
    "5.1.2(back)": "5.1",
    "6.0": "7.1",
    "6.0(front)": "7.1",
    "hexagonal": "7.1",
    "6.1": "7.1",
    "6.1(back)": "7.1",
    "6.1(front)": "7.1",
    "7.0": "7.1",
    "7.0(front)": "7.1",
    "7.1(wide)": "7.1",
    "7.1(wide-side)": "7.1",
    "octagonal": "7.1",
}
# Without a declared layout FFmpeg guesses its default one (3 -> 2.1, 4 -> 4.0, 5 -> 5.0, 7 -> 6.1):
# the destination must hold every channel of that guess.
OPUS_UNDECLARED_LAYOUT_BY_CHANNELS: Dict[int, str] = {
    1: "mono",
    2: "stereo",
    3: "5.1",
    4: "5.1",
    5: "5.1",
    6: "5.1",
    7: "7.1",
    8: "7.1",
}

COVER_ART_MIME: Dict[str, Tuple[str, str]] = {
    "mjpeg": ("image/jpeg", "jpg"),
    "png": ("image/png", "png"),
    "bmp": ("image/bmp", "bmp"),
    "webp": ("image/webp", "webp"),
}

CONTAINER_COMPAT_ATTACHMENTS: Set[str] = {"mkv"}
CONTAINER_COMPAT_ATTACHED_PIC: Dict[str, Set[str]] = {
    "mkv": {"mjpeg", "png", "bmp", "webp"},
    "mp4": {"mjpeg", "png"},
}

# --- Advanced options (QT-05D) ---

# Codec -> (label, software encoders in order of preference, hardware encoders). Hardware is only used after
# check_hardware_encoder(); NVENC is the only family exercised so far.
VIDEO_CODECS: Dict[str, Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = {
    "h264": ("H.264", ("libx264",), ("h264_nvenc",)),
    "hevc": ("H.265", ("libx265",), ("hevc_nvenc",)),
    "vp9": ("VP9", ("libvpx-vp9",), ()),
    "av1": ("AV1", ("libsvtav1", "libaom-av1"), ("av1_nvenc",)),
}
AUDIO_CODECS: Dict[str, Tuple[str, str]] = {
    "aac": ("AAC", "aac"),
    "mp3": ("MP3", "libmp3lame"),
    "opus": ("Opus", "libopus"),
    "ac3": ("AC-3", "ac3"),
    "flac": ("FLAC", "flac"),
}
# Codecs offered for encoding in each video format: (video, audio).
CONTAINER_ENCODE_CODECS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "mp4": (("h264", "hevc", "av1"), ("aac", "mp3", "ac3", "opus", "flac")),
    "mkv": (("h264", "hevc", "vp9", "av1"), ("aac", "mp3", "ac3", "opus", "flac")),
    "webm": (("vp9", "av1"), ("opus",)),
}
# Constant quality of each encoder, whose scales differ: (option, high, medium, low).
VIDEO_QUALITY: Dict[str, Tuple[str, int, int, int]] = {
    "libx264": ("crf", 18, 23, 28),
    "libx265": ("crf", 20, 26, 31),
    "libvpx-vp9": ("crf", 24, 32, 40),
    "libsvtav1": ("crf", 26, 35, 45),
    "libaom-av1": ("crf", 24, 32, 42),
    "h264_nvenc": ("cq", 19, 25, 31),
    "hevc_nvenc": ("cq", 21, 27, 33),
    "av1_nvenc": ("cq", 24, 32, 40),
}
QUALITY_LEVELS = ("high", "medium", "low")
AUDIO_ENCODER_RATES: Dict[str, Set[int]] = {
    "libopus": {48000},  # any other one is still decoded at 48 kHz
    "libmp3lame": {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000},
    "ac3": {32000, 44100, 48000},
}
AUDIO_ENCODER_MAX_KBPS: Dict[str, int] = {"libmp3lame": 320, "ac3": 640, "aac": 512, "libopus": 510}
LOSSLESS_ENCODERS = frozenset({"flac", "pcm_s16le"})
TEXT_SUBTITLES = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"})
VIDEO_OPTION_LABELS = {
    "video_codec": "codec de vídeo",
    "max_height": "resolução",
    "fps": "quadros por segundo",
    "quality": "qualidade",
    "video_bitrate": "taxa do vídeo",
    "hwaccel": "aceleração",
}
AUDIO_OPTION_LABELS = {
    "audio_codec": "codec de áudio",
    "audio_bitrate": "taxa do áudio",
    "channels": "canais",
    "sample_rate": "amostragem",
    "normalize": "volume",
}
LOUDNESS_TOLERANCE = 1.0  # LU, contract section 9
PEAK_LIMIT = 0.84  # -1.5 dBFS

VALID_REMUX_CONTAINERS = frozenset({"mp4", "mkv", "webm", "mov", "m4a", "mp3", "wav", "flac"})

_encoders_cache_lock = threading.Lock()
_encoders_cache: Dict[str, Set[str]] = {}
_hardware_cache_lock = threading.Lock()
_hardware_cache: Dict[Tuple[str, str], str] = {}


def find_ffmpeg() -> str:
    """Resolve ffmpeg binary path without requiring Whisper or network."""
    try:
        from database import get_setting

        configured = (get_setting("ffmpeg_path") or "").strip()
        if configured and Path(configured).exists():
            return configured
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if not found:
        raise MediaConversionError("FFmpeg não encontrado no sistema.")
    return found


def find_ffprobe() -> str:
    """Resolve ffprobe binary path (sibling of ffmpeg or PATH)."""
    try:
        ffmpeg_bin = find_ffmpeg()
        sibling = Path(ffmpeg_bin).with_name("ffprobe" + Path(ffmpeg_bin).suffix)
        if sibling.exists():
            return str(sibling)
    except Exception:
        pass
    found = shutil.which("ffprobe")
    if not found:
        raise MediaConversionError("FFprobe não encontrado no sistema.")
    return found


def _parse_rate(raw: Optional[str]) -> Optional[float]:
    if not raw or raw in ("0/0", "N/A"):
        return None
    try:
        if "/" in raw:
            num, den = raw.split("/", 1)
            d = float(den)
            return float(num) / d if d != 0 else None
        return float(raw)
    except (TypeError, ValueError):
        return None


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "" or str(raw).upper() == "N/A":
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except (TypeError, ValueError):
        return None


def _parse_signed_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "" or str(raw).upper() == "N/A":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _parse_hms_duration(raw: Optional[str]) -> Optional[float]:
    """Parse HH:MM:SS.ffffff duration strings stored in Matroska/WebM stream tags."""
    if not raw:
        return None
    m = re.match(r"^\s*(\d+):(\d+):(\d+(?:\.\d+)?)\s*$", str(raw))
    if not m:
        return _parse_float(raw)
    hours, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return hours * 3600.0 + mins * 60.0 + secs


def _extract_rotation(stream: Dict[str, Any]) -> int:
    """Extract normalized video rotation in degrees (0, 90, 180, 270) from side_data_list or tags."""
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and sd.get("rotation") is not None:
            try:
                angle = int(round(float(sd["rotation"]))) % 360
                if angle in (0, 90, 180, 270):
                    return angle
                return int(round(angle / 90.0) * 90) % 360
            except (TypeError, ValueError):
                pass
    tags = stream.get("tags") or {}
    for k in ("rotate", "ROTATE"):
        if tags.get(k) is not None:
            try:
                angle = int(round(float(tags[k]))) % 360
                return int(round(angle / 90.0) * 90) % 360
            except (TypeError, ValueError):
                pass
    return 0


def probe_media(path: str | Path, *, timeout: float = 30.0) -> Dict[str, Any]:
    """Run FFprobe in JSON mode (no shell, absolute path) and return normalized stream/format metadata."""
    target = Path(path).expanduser().resolve()
    if not target.exists() or not target.is_file():
        raise MediaConversionError(f"Arquivo de mídia não encontrado: {target}")

    ffprobe = find_ffprobe()
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(target),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise MediaConversionError(f"FFprobe falhou ao analisar '{target.name}': {err or proc.returncode}")

    try:
        raw = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise MediaConversionError(f"Saída JSON inválida do FFprobe para '{target.name}': {exc}") from exc

    fmt = raw.get("format") or {}
    raw_streams = raw.get("streams") or []
    is_matroska = "matroska" in str(fmt.get("format_name") or "").lower()

    video_streams: List[Dict[str, Any]] = []
    audio_streams: List[Dict[str, Any]] = []
    subtitle_streams: List[Dict[str, Any]] = []
    attachment_streams: List[Dict[str, Any]] = []
    other_streams: List[Dict[str, Any]] = []

    for idx, s in enumerate(raw_streams):
        stype = str(s.get("codec_type") or "").lower()
        s_idx = int(s.get("index", idx))
        codec = str(s.get("codec_name") or "").lower()
        tags = s.get("tags") or {}
        lang = tags.get("language") or tags.get("LANGUAGE")
        s_start = _parse_signed_float(s.get("start_time"))
        s_dur = _parse_float(s.get("duration"))
        tag_dur = _parse_hms_duration(tags.get("DURATION") or tags.get("duration"))
        # In Matroska/WebM the per-stream duration is only FFprobe's estimate from the container
        # (it may include a longer subtitle): the DURATION tag wins whenever it exists.
        dur_from_tag = tag_dur is not None and (is_matroska or s_dur is None)
        dur_estimated = is_matroska and not dur_from_tag
        if dur_from_tag:
            s_dur = tag_dur

        if stype == "video":
            disp = s.get("disposition") or {}
            if int(disp.get("attached_pic", 0) or 0) == 1:
                attachment_streams.append(
                    {
                        "index": s_idx,
                        "type": "attached_pic",
                        "codec_name": codec,
                        "language": lang,
                    }
                )
                continue
            avg_fps = _parse_rate(s.get("avg_frame_rate"))
            r_fps = _parse_rate(s.get("r_frame_rate"))
            is_vfr = bool(
                avg_fps is not None
                and r_fps is not None
                and r_fps > 0
                and abs(avg_fps - r_fps) / max(avg_fps, r_fps) > 0.05
            )
            w = int(s.get("width") or 0) or None
            h = int(s.get("height") or 0) or None
            rot = _extract_rotation(s)
            disp_w, disp_h = (h, w) if rot in (90, 270) else (w, h)
            video_streams.append(
                {
                    "index": s_idx,
                    "video_pos": len(video_streams),
                    "codec_name": codec,
                    "width": w,
                    "height": h,
                    "rotation": rot,
                    "display_width": disp_w,
                    "display_height": disp_h,
                    "avg_fps": round(avg_fps, 4) if avg_fps is not None else None,
                    "r_fps": round(r_fps, 4) if r_fps is not None else None,
                    "is_vfr": is_vfr,
                    "pix_fmt": s.get("pix_fmt"),
                    "start_time": s_start,
                    "duration": s_dur,
                    "duration_from_tag": dur_from_tag,
                    "duration_estimated": dur_estimated,
                    "language": lang,
                }
            )
        elif stype == "audio":
            audio_streams.append(
                {
                    "index": s_idx,
                    "audio_pos": len(audio_streams),
                    "codec_name": codec,
                    "channels": int(s.get("channels") or 0) or None,
                    "channel_layout": s.get("channel_layout") or None,
                    "sample_rate": int(s.get("sample_rate") or 0) or None,
                    "bit_rate": int(s.get("bit_rate") or 0) or None,
                    "start_time": s_start,
                    "duration": s_dur,
                    "duration_from_tag": dur_from_tag,
                    "duration_estimated": dur_estimated,
                    "language": lang,
                }
            )
        elif stype == "subtitle":
            subtitle_streams.append(
                {
                    "index": s_idx,
                    "codec_name": codec,
                    "language": lang,
                }
            )
        elif stype == "attachment":
            attachment_streams.append(
                {
                    "index": s_idx,
                    "type": "attachment",
                    "codec_name": codec,
                    "filename": tags.get("filename"),
                }
            )
        else:
            other_streams.append({"index": s_idx, "codec_type": stype, "codec_name": codec})

    duration = _parse_float(fmt.get("duration"))
    if duration is None:
        stream_durs = [
            d
            for d in (
                [v["duration"] for v in video_streams] + [a["duration"] for a in audio_streams]
            )
            if d is not None and d > 0
        ]
        if stream_durs:
            duration = max(stream_durs)

    size_bytes = int(fmt.get("size") or 0) or target.stat().st_size
    format_names = [f.strip().lower() for f in str(fmt.get("format_name") or "").split(",") if f.strip()]

    fmt_tags = fmt.get("tags") or {}
    return {
        "path": str(target),
        "filename": target.name,
        "major_brand": str(fmt_tags.get("major_brand") or "").strip().lower() or None,
        "format_name": str(fmt.get("format_name") or "").lower(),
        "format_names": format_names,
        "duration": duration,
        "size_bytes": int(size_bytes),
        "bit_rate": int(fmt.get("bit_rate") or 0) or None,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "attachment_streams": attachment_streams,
        "other_streams": other_streams,
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
        "has_subtitles": bool(subtitle_streams),
    }


class PacketTiming(NamedTuple):
    """What the packets of one stream really say, in seconds."""

    start: float
    end: float
    times: Sequence[float]  # presentation time of every packet, in file order
    size: int  # bytes of encoded data


def _read_ffprobe_lines(
    path: str | Path,
    args: Sequence[str],
    handle_line: Callable[[str], None],
    cancel_check: Optional[Callable[[], bool]],
) -> bool:
    """Run FFprobe as a cancellable subprocess, without a fixed timeout that would fail on large files.
    Returns False when it fails."""
    proc = subprocess.Popen(
        [find_ffprobe(), "-v", "error", *args, "-of", "csv=p=0", str(Path(path).expanduser().resolve())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    if not register_child(proc, record_in_db=True):
        stop_child(proc, timeout=5.0)
        raise ConversionCancelledError("Leitura de duração interrompida durante o encerramento.")

    def _read_out():
        assert proc.stdout is not None
        with proc.stdout:
            for raw_line in proc.stdout:
                handle_line(raw_line.decode("ascii", errors="replace").strip())

    def _drain_err():
        assert proc.stderr is not None
        with proc.stderr:
            proc.stderr.read()

    readers = [
        threading.Thread(target=_read_out, name="ffprobe-dur-stdout", daemon=True),
        threading.Thread(target=_drain_err, name="ffprobe-dur-stderr", daemon=True),
    ]
    for t in readers:
        t.start()

    cancelled = False
    try:
        while any(t.is_alive() for t in readers) or proc.poll() is None:
            if cancel_check and cancel_check():
                cancelled = True
                break
            readers[0].join(timeout=0.1)
            if not readers[0].is_alive():
                readers[1].join(timeout=0.1)
    finally:
        if proc.poll() is None:
            stop_child(proc, timeout=5.0)
        for t in readers:
            t.join(timeout=2.0)
        unregister_child(proc)

    if cancelled:
        raise ConversionCancelledError("Leitura de duração cancelada.")
    return proc.returncode == 0


def _last_audio_seconds(
    path: str | Path, index: int, last: float, cancel_check: Optional[Callable[[], bool]]
) -> float:
    """Decode only the end of an audio stream: seconds in the packet presented at `last` (0 when unreadable)."""
    samples: Dict[float, int] = {}
    rates: List[int] = []

    def _read_frame(line: str) -> None:
        fields = line.split(",")
        if len(fields) == 1 and fields[0].isdigit():
            rates.append(int(fields[0]))
        elif len(fields) >= 2 and fields[1].isdigit() and _parse_signed_float(fields[0]) is not None:
            samples[float(fields[0])] = int(fields[1])

    _read_ffprobe_lines(
        path,
        ["-select_streams", str(index), "-read_intervals", f"{last:.6f}%",
         "-show_entries", "frame=pts_time,nb_samples:stream=sample_rate"],
        _read_frame,
        cancel_check,
    )
    return samples.get(last, 0) / rates[-1] if rates and rates[-1] else 0.0


def probe_stream_timings(
    path: str | Path,
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Optional[Dict[int, PacketTiming]]:
    """Read the real PacketTiming of every stream from its packets, in a single FFprobe pass (S1, R3).

    Packets hidden by an edit list are ignored, and video only counts from its first keyframe: what
    comes before cannot be decoded (e.g. TS recordings starting in the middle of a GOP).
    Returns None when FFprobe fails.
    """
    if cancel_check and cancel_check():
        raise ConversionCancelledError("Leitura de duração cancelada.")

    times: Dict[int, array] = {}
    ends: Dict[int, float] = {}
    sizes: Dict[int, int] = {}
    has_key: Set[int] = set()
    open_ends: Dict[int, float] = {}  # audio streams whose last packet has no duration

    def _read_packet(line: str) -> None:
        fields = line.split(",")
        if len(fields) < 7 or not fields[1].isdigit():
            return
        kind, idx, flags = fields[0], int(fields[1]), fields[6]
        if idx not in has_key and (kind != "video" or "K" in flags):
            # Also when hidden: in a trimmed video, the visible frames are decoded from it.
            has_key.add(idx)
            times.pop(idx, None)  # only undecodable packets so far
            ends.pop(idx, None)
            sizes.pop(idx, None)
        pts = _parse_signed_float(fields[2])
        start = pts if pts is not None else _parse_signed_float(fields[3])
        if start is None or "D" in flags:
            return
        times.setdefault(idx, array("d")).append(start)
        duration = _parse_float(fields[4]) or 0.0
        end = start + duration
        if end >= ends.get(idx, end):
            open_ends.pop(idx, None)
            if kind == "audio" and not duration:
                open_ends[idx] = start
        ends[idx] = max(end, ends.get(idx, end))
        sizes[idx] = sizes.get(idx, 0) + (int(fields[5]) if fields[5].isdigit() else 0)

    if not _read_ffprobe_lines(
        path,
        ["-show_entries", "packet=codec_type,stream_index,pts_time,dts_time,duration_time,size,flags"],
        _read_packet,
        cancel_check,
    ):
        return None
    for idx, last in open_ends.items():
        # Matroska may not state how long the last audio packet lasts (ALAC): its samples do.
        ends[idx] = max(ends[idx], last + _last_audio_seconds(path, idx, last, cancel_check))
    return {idx: PacketTiming(min(found), ends[idx], found, sizes[idx]) for idx, found in times.items()}


def _stream_timing_from_metadata(stream: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    """Return (start_time, end_time) of one audio/video stream, or None when only packets can tell (S1)."""
    s_dur = stream.get("duration")
    if s_dur is None or float(s_dur) <= 0 or stream.get("duration_estimated"):
        return None
    start = float(stream.get("start_time") or 0.0)
    if stream.get("duration_from_tag"):
        # FFmpeg writes DURATION as the END timestamp of the stream (start already included).
        return (start, max(start, float(s_dur)))
    return (start, start + float(s_dur))


def resolve_expected_duration(
    source_probe: Dict[str, Any],
    plan: Dict[str, Any],
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Optional[float]:
    """Expected output duration, for progress only: audio & video going to output, never subtitles (R3).

    Uses metadata and reads the packets only when it is missing; validation always uses the packets."""
    streams = _planned_streams(plan)
    timings: List[Any] = [_stream_timing_from_metadata(st) for st in streams]
    if any(t is None for t in timings):
        packets = probe_stream_timings(source_probe["path"], cancel_check=cancel_check)
        if packets is not None:
            timings = [packets.get(int(st["index"])) for st in streams]
    valid = [t for t in timings if t is not None]
    if not valid:
        return source_probe.get("duration")
    return max(t[1] for t in valid) - min(t[0] for t in valid) or source_probe.get("duration")


def _planned_streams(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Source video & audio streams going to output, in output order."""
    video = [] if plan.get("audio_only") else list(plan.get("selected_video") or [])
    return [*video, *(plan.get("selected_audio") or [])]


def _median_step(times: Sequence[float]) -> float:
    """Usual interval between packets (0 with fewer than two)."""
    steps = sorted(b - a for a, b in zip(times, times[1:]))
    return steps[len(steps) // 2] if steps else 0.0


def _lost_seconds(source: Sequence[float], output: Sequence[float]) -> float:
    """Seconds without packets in the output where the source has content. Both lists sorted, same origin.

    An interval is a hole only when clearly longer than the usual one of THAT stream, so slow video (2 fps,
    slides) has none. Source intervals count from midway between both and with a margin, so that rounding
    between containers never turns an interval that exists in the source into a loss; a hole elsewhere is one."""
    usual = max(_median_step(source), _median_step(output))
    limit = max(MIN_HOLE_SECONDS, 1.5 * usual)
    known = [(a - limit, b + limit) for a, b in zip(source, source[1:]) if b - a > (usual + limit) / 2]
    known_ends = [b for _a, b in known]
    lost = 0.0
    for a, b in zip(output, output[1:]):
        if b - a <= limit:
            continue
        pos = a + usual
        k = bisect_left(known_ends, pos)
        while k < len(known) and known[k][0] < b:
            lost += max(0.0, known[k][0] - pos)
            pos = max(pos, known[k][1])
            k += 1
        lost += max(0.0, b - pos)
    return lost


def _find_content_mismatch(
    source: Sequence[Optional[PacketTiming]],
    output: Sequence[Optional[PacketTiming]],
    labels: Sequence[str],
    *,
    copied: Sequence[bool],
) -> Optional[str]:
    """Describe the first stream that starts, ends or lasts differently or lost content, if any (S1, REV-01).

    Copied streams must also keep their packets or, when the container groups them differently (PCM, WMA in
    WAV), their bytes; bytes alone change when only the packaging does (AAC leaving TS)."""
    src_origin = min((t.start for t in source if t is not None), default=0.0)
    out_origin = min((t.start for t in output if t is not None), default=0.0)
    for exp, got, label, same_packets in zip(source, output, labels, copied):
        if exp is None:
            continue
        if got is None:
            return f"A faixa de {label} da saída não tem conteúdo."
        exp_start, exp_end = exp.start - src_origin, exp.end - src_origin
        got_start, got_end = got.start - out_origin, got.end - out_origin
        exp_dur, got_dur = exp_end - exp_start, got_end - got_start
        tol = max(DURATION_TOLERANCE_MIN_SECONDS, DURATION_TOLERANCE_RATIO * exp_dur)
        if max(abs(got_start - exp_start), abs(got_end - exp_end), abs(got_dur - exp_dur)) > tol:
            return (
                f"Duração da faixa de {label} na saída ({got_dur:.2f}s, de {got_start:.2f}s a {got_end:.2f}s) "
                f"diverge do esperado ({exp_dur:.2f}s, de {exp_start:.2f}s a {exp_end:.2f}s) "
                f"acima da tolerância ({tol:.2f}s)."
            )
        exp_times = sorted(t - src_origin for t in exp.times)
        got_times = sorted(t - out_origin for t in got.times)
        if same_packets:
            usual = _median_step(exp_times)
            allowed = max(1, int(tol / usual)) if usual > 0 else 1
            share = allowed / len(exp_times)
            if abs(len(got_times) - len(exp_times)) > allowed and abs(got.size - exp.size) > share * exp.size:
                return (
                    f"A faixa de {label} da saída tem {len(got_times)} pacotes e a origem tem {len(exp_times)}: "
                    f"a cópia não preservou o conteúdo."
                )
        lost = _lost_seconds(exp_times, got_times)
        if lost > tol:
            return f"A faixa de {label} da saída perdeu {lost:.2f}s de conteúdo no meio (tolerância {tol:.2f}s)."
    return None


def _frame_rate(timing: Optional[PacketTiming]) -> Optional[float]:
    """Average frame rate from the packets: unlike metadata, independent of the last frame duration."""
    span = max(timing.times) - timing.start if timing is not None else 0.0
    return (len(timing.times) - 1) / span if timing is not None and span > 0 else None


def _output_container_matches(path: Path, out_probe: Dict[str, Any], container: str) -> bool:
    """True when the file content (never its extension) is of the requested container (contract section 9)."""
    names = set(out_probe.get("format_names") or [])
    if container in ("mkv", "webm"):
        if "matroska" not in names:
            return False
        # FFprobe reports "matroska,webm" for both: the EBML DocType tells them apart.
        with open(path, "rb") as fh:
            found = re.search(rb"\x42\x82[\x81-\x88](matroska|webm)", fh.read(4096))
        return bool(found) and found.group(1) == (b"webm" if container == "webm" else b"matroska")
    if container in ("mp4", "mov", "m4a"):
        brand = out_probe.get("major_brand") or ""
        family = "mov" if brand == "qt" else ("m4a" if brand == "m4a" else "mp4")
        return "mp4" in names and family == container
    return container in names


def detect_encoders(*, force_refresh: bool = False) -> Set[str]:
    """Return the set of installed FFmpeg encoder names."""
    ffmpeg = find_ffmpeg()
    with _encoders_cache_lock:
        if not force_refresh and ffmpeg in _encoders_cache:
            return set(_encoders_cache[ffmpeg])

    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        raise MediaConversionError(f"Falha ao listar encoders do FFmpeg: {(proc.stderr or '').strip()}")

    encoders: Set[str] = set()
    line_re = re.compile(r"^\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+([A-Za-z0-9_\-]+)\s+")
    for line in (proc.stdout or "").splitlines():
        m = line_re.match(line)
        if m:
            encoders.add(m.group(1).lower())

    with _encoders_cache_lock:
        _encoders_cache[ffmpeg] = set(encoders)
    return encoders


def video_encoder_args(
    encoder: str, pos: int = 0, *, quality: Optional[str] = None, bitrate_kbps: Optional[int] = None
) -> List[str]:
    """Output arguments of one encoded video stream: 8 bits, by constant quality or by bitrate."""
    args = [f"-c:v:{pos}", encoder]
    if not encoder.startswith("libvpx"):
        args.extend([f"-pix_fmt:v:{pos}", "yuv420p"])
    if bitrate_kbps:
        return [*args, f"-b:v:{pos}", f"{bitrate_kbps}k"]
    if quality is None and encoder in ("libx264", "libvpx"):
        return args  # the encoder default
    option, *levels = VIDEO_QUALITY[encoder]
    value = str(levels[QUALITY_LEVELS.index(quality or "medium")])
    if option == "cq":
        args.extend([f"-rc:v:{pos}", "vbr"])
    if encoder not in ("libx264", "libx265", "libsvtav1"):
        args.extend([f"-b:v:{pos}", "0"])  # otherwise the default bitrate also limits the quality
    return [*args, f"-{option}:v:{pos}", value]


def check_hardware_encoder(encoder: str, *, available_encoders: Optional[Set[str]] = None) -> str:
    """Why a hardware encoder cannot be used here, or "" when a short real conversion with it worked (K-04).

    Being listed by FFmpeg says nothing about the graphics card or its driver. Kept until the program closes."""
    if encoder not in (available_encoders if available_encoders is not None else detect_encoders()):
        return "não está nesta instalação do FFmpeg"
    ffmpeg = find_ffmpeg()
    with _hardware_cache_lock:
        if (ffmpeg, encoder) not in _hardware_cache:
            cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=0.5",
                   *video_encoder_args(encoder), "-f", "matroska", "pipe:1"]
            try:
                proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=20.0, check=False)
                worked = proc.returncode == 0 and bool(proc.stdout)
                reason = "" if worked else "a conversão de teste falhou neste computador"
            except subprocess.TimeoutExpired:
                reason = "a conversão de teste não terminou"
            _hardware_cache[ffmpeg, encoder] = reason
        return _hardware_cache[ffmpeg, encoder]


def _is_container_compatible_for_remux(
    container: str,
    *,
    video_streams: Sequence[Dict[str, Any]],
    audio_streams: Sequence[Dict[str, Any]],
    audio_only: bool = False,
) -> Tuple[bool, str]:
    cont = container.lower()
    if audio_only:
        allowed_a = CONTAINER_COMPAT_AUDIO.get(cont, set())
        if not audio_streams:
            return False, "O arquivo de origem não possui faixa de áudio."
        for a in audio_streams:
            c = (a.get("codec_name") or "").lower()
            if c not in allowed_a:
                return (
                    False,
                    f"Codec de áudio '{c}' não é compatível com cópia direta no contêiner '{cont}' "
                    f"(aceitos: {sorted(allowed_a)}).",
                )
        return True, ""

    allowed_v = CONTAINER_COMPAT_VIDEO.get(cont, set())
    allowed_a = CONTAINER_COMPAT_AUDIO.get(cont, set())
    for v in video_streams:
        c = (v.get("codec_name") or "").lower()
        if c not in allowed_v:
            return (
                False,
                f"Codec de vídeo '{c}' não é compatível com troca de contêiner sem recodificar para '{cont}' "
                f"(aceitos: {sorted(allowed_v)}).",
            )
    for a in audio_streams:
        c = (a.get("codec_name") or "").lower()
        if c not in allowed_a:
            return (
                False,
                f"Codec de áudio '{c}' não é compatível com troca de contêiner sem recodificar para '{cont}' "
                f"(aceitos: {sorted(allowed_a)}).",
            )
    return True, ""


def _pick_encoder(primary: Optional[str], fallbacks: Sequence[str], available: Set[str]) -> Optional[str]:
    if not primary:
        return None
    if primary.lower() in available:
        return primary
    for fb in fallbacks:
        if fb.lower() in available:
            return fb
    raise ConversionCompatibilityError(
        f"Encoder obrigatório '{primary}' não está disponível nesta instalação do FFmpeg."
    )


def _reencoding_options(
    advanced: Dict[str, Any], profile_id: str, container: str, audio_only: bool
) -> List[str]:
    """Advanced options that act on encoded content; refuses those the chosen format cannot follow."""
    video = [label for key, label in VIDEO_OPTION_LABELS.items() if advanced.get(key) not in (None, "off")]
    audio = [label for key, label in AUDIO_OPTION_LABELS.items() if advanced.get(key) not in (None, "off")]
    if profile_id == "remux" and (video or audio):
        raise ConversionCompatibilityError(
            f"Trocar só o contêiner mantém o vídeo e o áudio como estão. "
            f"Não aceita mudar: {', '.join(video + audio)}."
        )
    if audio_only and video:
        raise ConversionCompatibilityError(f"{container.upper()} só tem áudio. Não aceita mudar: {', '.join(video)}.")
    if audio_only and advanced.get("audio_codec"):
        raise ConversionCompatibilityError(f"O formato {container.upper()} já define o codec de áudio.")
    return video + audio


def _plan_subtitle_files(
    streams: Sequence[Dict[str, Any]], mode: str, discarded: List[Dict[str, Any]], audio_only: bool
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Subtitles saved as separate SRT files, and notes. Those left out go to `discarded`."""
    if mode == "copy":
        return [], []
    left_out = {(d["type"], d["index"]) for d in discarded}
    if mode == "none" or not streams:
        discarded.extend(
            {"type": "subtitle", "index": s["index"], "codec": s["codec_name"], "by_choice": True}
            for s in streams
            if ("subtitle", s["index"]) not in left_out
        )
        return [], ["não tem legenda para salvar"] if mode == "extract" else []
    files: List[Dict[str, Any]] = []
    names: Set[str] = set()
    for s in streams:
        codec = (s.get("codec_name") or "").lower()
        if codec not in TEXT_SUBTITLES:
            if ("subtitle", s["index"]) not in left_out:
                discarded.append({"type": "subtitle", "index": s["index"], "codec": codec})
            continue
        language = re.sub(r"[^A-Za-z0-9-]", "", str(s.get("language") or ""))
        base = language if language and language != "und" else "legenda"
        name = next(n for n in (base, *(f"{base}-{i}" for i in range(2, len(streams) + 2))) if n not in names)
        names.add(name)
        files.append({"index": s["index"], "codec": codec, "name": name})
    if not files:
        kinds = ", ".join(sorted({str(s.get("codec_name") or "?") for s in streams}))
        raise ConversionCompatibilityError(
            f"A legenda deste arquivo é imagem ({kinds}), e não texto: não dá para salvar em .srt. "
            f"Escolha manter ou tirar as legendas."
        )
    if audio_only:  # saved apart, so not lost
        saved = {f["index"] for f in files}
        discarded[:] = [d for d in discarded if d["type"] != "subtitle" or d["index"] not in saved]
    return files, []


def _fit_height(width: int, height: int, limit: int) -> Tuple[int, int]:
    """Even dimensions inside the 16:9 box of `limit` lines (upright for portrait video), never enlarged."""
    long_side = round(limit * 16 / 9)
    box_w, box_h = (long_side, limit) if width >= height else (limit, long_side)
    scale = min(1.0, box_w / width, box_h / height)
    if scale == 1.0:
        return width, height
    return max(2, round(width * scale / 2) * 2), max(2, round(height * scale / 2) * 2)


def _choose_video_encoder(codec: str, hwaccel: str, encoders: Set[str]) -> Tuple[str, bool, List[str]]:
    """(encoder, whether software may take over if it fails, notes). A named encoder is never replaced."""
    label, software, hardware = VIDEO_CODECS[codec]
    if hwaccel not in ("off", "auto"):
        reason = check_hardware_encoder(hwaccel, available_encoders=encoders)
        if reason:
            raise ConversionCompatibilityError(f"A aceleração {hwaccel} não pode ser usada: {reason}.")
        return hwaccel, False, []
    if hwaccel == "auto":
        for name in hardware:
            if not check_hardware_encoder(name, available_encoders=encoders):
                return name, True, []
    note = [f"sem aceleração para {label}: usa o processador"] if hwaccel == "auto" else []
    return str(_pick_encoder(software[0], software[1:], encoders)), False, note


def _plan_advanced_codecs(
    prof: Dict[str, Any],
    advanced: Dict[str, Any],
    container: str,
    video: Sequence[Dict[str, Any]],
    audio: Sequence[Dict[str, Any]],
    *,
    allow_reencode: bool,
    encoders: Set[str],
) -> Dict[str, Any]:
    """Copy or encode video and audio apart, each only when the format or a chosen option needs it."""
    out: Dict[str, Any] = {
        "notes": [], "video_encoder": None, "audio_encoder": None, "video_filters": {}, "audio_filters": {},
        "audio_args": [], "expected_video": [], "expected_audio": [], "normalize": None, "hardware_fallback": False,
    }
    video_choices, audio_choices = CONTAINER_ENCODE_CODECS.get(container, ((), ()))
    for key, choices, table in (("video_codec", video_choices, VIDEO_CODECS), ("audio_codec", audio_choices, AUDIO_CODECS)):
        if advanced.get(key) and advanced[key] not in choices:
            raise ConversionCompatibilityError(
                f"{container.upper()} não aceita {table[advanced[key]][0]}. "
                f"Use {', '.join(table[c][0] for c in choices)}."
            )
    reasons: List[str] = []

    # Video
    wanted = {advanced["video_codec"]} if advanced.get("video_codec") else set(prof["video_codec_names"])
    sizes = [(v.get("display_width") or 0, v.get("display_height") or 0) for v in video]
    limit, fps = advanced.get("max_height"), advanced.get("fps")
    fitted = [_fit_height(w, h, limit) if limit and w and h else (w, h) for w, h in sizes]
    if limit and video and fitted == sizes:
        out["notes"].append(f"já cabe em {limit}p: a resolução não muda")
    video_reasons = [
        text
        for applies, text in (
            (any(v["codec_name"] not in wanted for v in video), "o codec de vídeo muda"),
            (fitted != sizes, "a resolução muda"),
            (bool(video) and fps, "os quadros por segundo foram escolhidos"),  # the declared rate may be nominal
            (bool(video) and advanced.get("quality"), "a qualidade foi escolhida"),
            (bool(video) and advanced.get("video_bitrate"), "a taxa do vídeo foi escolhida"),
        )
        if applies
    ]
    hwaccel = advanced.get("hwaccel") or "off"
    codec = advanced.get("video_codec") or (prof["video_codec_names"] or ("",))[0]
    if video and hwaccel not in ("off", "auto") and hwaccel not in VIDEO_CODECS[codec][2]:
        raise ConversionCompatibilityError(f"A aceleração {hwaccel} não produz {VIDEO_CODECS[codec][0]}.")
    if video and not video_reasons:
        out["video_encoder"] = "copy"
        if hwaccel != "off":
            out["notes"].append("o vídeo é copiado: a aceleração não é usada")
    out["expected_video_codecs"] = [{v["codec_name"]} for v in video]
    if video_reasons:
        reasons.extend(video_reasons)
        out["expected_video_codecs"] = [{codec} for _ in video]

    # Audio
    wanted = {advanced["audio_codec"]} if advanced.get("audio_codec") else set(prof["audio_codec_names"])
    channels, rate = advanced.get("channels"), advanced.get("sample_rate")
    kbps, target = advanced.get("audio_bitrate"), advanced.get("normalize")
    target = None if target == "off" else target
    audio_reasons = [
        text
        for applies, text in (
            (any(a["codec_name"] not in wanted for a in audio), "o codec de áudio muda"),
            (channels and any(a.get("channels") != channels for a in audio), "os canais mudam"),
            (rate and any(a.get("sample_rate") != rate for a in audio), "a amostragem muda"),
            (bool(audio) and kbps, "a taxa do áudio foi escolhida"),
            (bool(audio) and target is not None, "o volume muda"),
        )
        if applies
    ]
    out["expected_audio_codecs"] = [{a["codec_name"]} for a in audio]
    if audio and not audio_reasons:
        out["audio_encoder"] = "copy"
    if audio_reasons:
        reasons.extend(audio_reasons)
        name = advanced.get("audio_codec") or prof["audio_codec_names"][0]
        out["expected_audio_codecs"] = [{name} for _ in audio]
        encoder = AUDIO_CODECS[name][1] if name in AUDIO_CODECS else str(prof["audio_encoder"])
        label = AUDIO_CODECS[name][0] if name in AUDIO_CODECS else container.upper()
        rates = AUDIO_ENCODER_RATES.get(encoder)
        if rate and rates and rate not in rates:
            raise ConversionCompatibilityError(
                f"{label} não aceita {rate} Hz. Use {', '.join(str(r) for r in sorted(rates))} Hz."
            )
        if kbps:
            if encoder in LOSSLESS_ENCODERS:
                raise ConversionCompatibilityError(f"{label} não perde qualidade e por isso não tem taxa para escolher.")
            most = AUDIO_ENCODER_MAX_KBPS[encoder]
            if encoder == "libopus":
                most = min(most, 256 * min((channels or a.get("channels") or 1) for a in audio))
            if kbps > most:
                raise ConversionCompatibilityError(f"{label} vai até {most} kbps nesta faixa. Escolha uma taxa menor.")
            out["audio_args"].extend(["-b:a", f"{kbps}k"])
        if rate:
            out["audio_args"].extend(["-ar", str(rate)])
        if channels:
            layout = {1: "mono", 2: "stereo"}[channels]
            out["audio_filters"] = {pos: f"aformat=channel_layouts={layout}" for pos in range(len(audio))}
        elif target is not None and encoder == "libmp3lame":  # MP3 mixes down to stereo: measure what will be heard
            out["audio_filters"] = {
                pos: "aformat=channel_layouts=stereo" for pos, a in enumerate(audio) if (a.get("channels") or 0) > 2
            }
        out["normalize"] = target
        out["expected_audio"] = [{"channels": channels, "sample_rate": rate} for _ in audio]
        out["audio_encoder"] = encoder

    if reasons and not allow_reencode:
        raise ReencodeRequiredError(f"Recodificação necessária (defina allow_reencode=True): {'; '.join(reasons)}.")
    if audio_reasons:
        out["audio_encoder"] = _pick_encoder(out["audio_encoder"], (), encoders)
    if video_reasons:
        encoder, out["hardware_fallback"], notes = _choose_video_encoder(codec, hwaccel, encoders)
        out["video_encoder"] = encoder
        out["notes"].extend(notes)
        for pos, ((w, h), source) in enumerate(zip(fitted, sizes)):
            if (w % 2 or h % 2) and not encoder.startswith("libvpx"):
                raise ConversionCompatibilityError(
                    f"Dimensões ímpares ({w}x{h}) não são aceitas por {VIDEO_CODECS[codec][0]}. "
                    f"Escolha uma resolução menor ou o codec VP9, em MKV ou WebM."
                )
            filters = [f"fps={fps}"] if fps else []
            if (w, h) != source:
                filters.append(f"scale={w}:{h}")
            if filters:
                out["video_filters"][pos] = ",".join(filters)
            out["expected_video"].append({"size": (w, h) if w and h else None, "fps": fps})
    return out


def plan_conversion(
    probe: Dict[str, Any],
    options: Dict[str, Any],
    *,
    available_encoders: Optional[Set[str]] = None,
    enforce_discard_confirmation: bool = True,
) -> Dict[str, Any]:
    """Decide operation ('remux' | 'transcode' | 'extract'), validate compatibility,
    map streams explicitly, preserve compatible subtitles/attachments (D6), report/enforce
    discarded streams confirmation, handle odd dimensions & 5.1(side) -> Opus (D8)."""
    profile_id = str(options.get("profile") or "").strip().lower()
    if profile_id not in SIMPLE_PROFILES:
        raise ConversionCompatibilityError(f"Perfil de conversão desconhecido: {profile_id!r}")

    prof = SIMPLE_PROFILES[profile_id]
    allow_reencode = bool(options.get("allow_reencode", False))
    confirm_discard = bool(options.get("confirm_discard_streams", False))
    advanced: Dict[str, Any] = dict(options.get("advanced") or {})
    take_all = profile_id == "remux" or advanced.get("tracks") == "all"
    subtitle_mode = advanced.get("subtitles") or "copy"

    video_streams = list(probe.get("video_streams") or [])
    audio_streams = list(probe.get("audio_streams") or [])
    subtitle_streams = list(probe.get("subtitle_streams") or [])
    attachment_streams = list(probe.get("attachment_streams") or [])
    other_streams = list(probe.get("other_streams") or [])

    if profile_id == "remux":
        target_container = str(options.get("target_container") or "").strip().lower()
        if not target_container:
            src_ext = Path(probe["path"]).suffix.lstrip(".").lower()
            target_container = "mkv" if src_ext == "mp4" else "mp4"
        if target_container not in VALID_REMUX_CONTAINERS:
            raise ConversionCompatibilityError(
                f"Contêiner de destino inválido para troca sem recodificar: {target_container!r}"
            )
        audio_only = target_container in ("mp3", "m4a", "wav", "flac")
    else:
        target_container = str(prof["container"])
        audio_only = bool(prof["audio_only"])
    reencoding = _reencoding_options(advanced, profile_id, target_container, audio_only)

    sel_video_idx = options.get("video_stream_index")
    sel_audio_idx = options.get("audio_stream_index")

    selected_video: List[Dict[str, Any]] = []
    selected_audio: List[Dict[str, Any]] = []
    selected_subtitles: List[Dict[str, Any]] = []
    subtitle_conversions: List[Dict[str, Any]] = []
    selected_attachments: List[Dict[str, Any]] = []
    selected_cover_art: List[Dict[str, Any]] = []
    discarded: List[Dict[str, Any]] = []

    if audio_only:
        if not audio_streams:
            raise ConversionCompatibilityError(
                "Não é possível extrair áudio: o arquivo de origem não possui faixa de áudio."
            )
        if sel_audio_idx is not None:
            idx_i = int(sel_audio_idx)
            if idx_i < 0 or idx_i >= len(audio_streams):
                raise ConversionCompatibilityError(
                    f"A {idx_i + 1}ª faixa de áudio não existe neste arquivo, que tem {len(audio_streams)}."
                )
            selected_audio = [audio_streams[idx_i]]
        elif advanced.get("tracks") == "all" and len(audio_streams) > 1:
            raise ConversionCompatibilityError(
                f"{target_container.upper()} leva uma faixa de áudio só, e este arquivo tem {len(audio_streams)}. "
                f"Escolha uma faixa ou use MP4 ou MKV."
            )
        else:
            selected_audio = [audio_streams[0]]
        for v in video_streams:
            discarded.append({"type": "video", "index": v["index"], "codec": v["codec_name"]})
        chosen_a_idxs = {a["index"] for a in selected_audio}
        for a in audio_streams:
            if a["index"] not in chosen_a_idxs:
                discarded.append({"type": "audio", "index": a["index"], "codec": a["codec_name"]})
        for s in subtitle_streams:
            discarded.append({"type": "subtitle", "index": s["index"], "codec": s["codec_name"]})
        for att in attachment_streams:
            discarded.append({"type": att["type"], "index": att["index"], "codec": att["codec_name"]})
    else:
        if not video_streams:
            raise ConversionCompatibilityError(
                f"Não é possível converter para '{target_container}': o arquivo de origem não possui faixa de vídeo."
            )
        if sel_video_idx is None:
            selected_video = list(video_streams) if take_all else [video_streams[0]]
        else:
            v_pos = int(sel_video_idx)
            if v_pos < 0 or v_pos >= len(video_streams):
                raise ConversionCompatibilityError(
                    f"A {v_pos + 1}ª faixa de vídeo não existe neste arquivo, que tem {len(video_streams)}."
                )
            selected_video = [video_streams[v_pos]]

        if audio_streams:
            if sel_audio_idx is None:
                selected_audio = list(audio_streams) if take_all else [audio_streams[0]]
            else:
                a_pos = int(sel_audio_idx)
                if a_pos < 0 or a_pos >= len(audio_streams):
                    raise ConversionCompatibilityError(
                        f"A {a_pos + 1}ª faixa de áudio não existe neste arquivo, que tem {len(audio_streams)}."
                    )
                selected_audio = [audio_streams[a_pos]]

        # Preserve compatible subtitles (or convert compatible text subtitles like mov_text -> srt for MKV, R2)
        compat_subs = CONTAINER_COMPAT_SUBTITLE.get(target_container, set())
        for s in subtitle_streams if subtitle_mode == "copy" else ():
            sc = (s.get("codec_name") or "").lower()
            if sc in compat_subs:
                selected_subtitles.append({**s, "target_codec": "copy"})
            elif (sc, target_container) in SUBTITLE_CONVERT_TO_CONTAINER:
                dst_sc, note = SUBTITLE_CONVERT_TO_CONTAINER[(sc, target_container)]
                selected_subtitles.append({**s, "target_codec": dst_sc})
                subtitle_conversions.append(
                    {"index": s["index"], "from": sc, "to": dst_sc, "note": note}
                )
            else:
                discarded.append({"type": "subtitle", "index": s["index"], "codec": s["codec_name"]})

        # R1: Separate regular attachments from cover art (attached_pic)
        compat_pics = CONTAINER_COMPAT_ATTACHED_PIC.get(target_container, set())
        for att in attachment_streams:
            if att["type"] == "attachment" and target_container in CONTAINER_COMPAT_ATTACHMENTS:
                selected_attachments.append(att)
            elif att["type"] == "attached_pic" and (att.get("codec_name") or "").lower() in compat_pics:
                selected_cover_art.append(att)
            else:
                discarded.append({"type": att["type"], "index": att["index"], "codec": att["codec_name"]})

        chosen_v = {v["index"] for v in selected_video}
        chosen_a = {a["index"] for a in selected_audio}
        for v in video_streams:
            if v["index"] not in chosen_v:
                discarded.append({"type": "video", "index": v["index"], "codec": v["codec_name"]})
        for a in audio_streams:
            if a["index"] not in chosen_a:
                discarded.append({"type": "audio", "index": a["index"], "codec": a["codec_name"]})

    subtitle_files, option_notes = _plan_subtitle_files(subtitle_streams, subtitle_mode, discarded, audio_only)

    # R5: Data/other streams (e.g. tmcd timecode) are ALWAYS reported in discarded_streams,
    # but NEVER require confirm_discard_streams=True!
    for oth in other_streams:
        discarded.append(
            {
                "type": oth.get("codec_type") or "data",
                "index": oth["index"],
                "codec": oth.get("codec_name") or "",
            }
        )

    confirmable_discarded = [
        d
        for d in discarded
        if d.get("type") in ("video", "audio", "subtitle", "attachment", "attached_pic") and not d.get("by_choice")
    ]
    requires_discard_confirmation = bool(not audio_only and confirmable_discarded)
    if enforce_discard_confirmation and requires_discard_confirmation and not confirm_discard:
        summary = ", ".join(f"{d['type']}#{d['index']}({d.get('codec') or '?'})" for d in confirmable_discarded)
        raise DiscardStreamsConfirmationError(
            f"A conversão descartará {len(confirmable_discarded)} faixa(s) incompatível(is)/extra(s): {summary}. "
            f"Confirme com confirm_discard_streams=True para continuar.",
            discarded_streams=discarded,
        )

    # Determine whether remux (-c copy) satisfies the request
    remux_ok, remux_reason = _is_container_compatible_for_remux(
        target_container,
        video_streams=selected_video,
        audio_streams=selected_audio,
        audio_only=audio_only,
    )
    profile_matches_source = remux_ok
    if profile_id != "remux" and remux_ok:
        if not audio_only:
            want_v = set(prof["video_codec_names"])
            want_a = set(prof["audio_codec_names"])
            if want_v and any((v.get("codec_name") or "").lower() not in want_v for v in selected_video):
                profile_matches_source = False
                remux_reason = (
                    f"Codec de vídeo de origem ({[v['codec_name'] for v in selected_video]}) "
                    f"exige recodificação para o perfil '{profile_id}' ({sorted(want_v)})."
                )
            elif want_a and selected_audio and any((a.get("codec_name") or "").lower() not in want_a for a in selected_audio):
                profile_matches_source = False
                remux_reason = (
                    f"Codec de áudio de origem ({[a['codec_name'] for a in selected_audio]}) "
                    f"exige recodificação para o perfil '{profile_id}' ({sorted(want_a)})."
                )
        else:
            want_a = set(prof["audio_codec_names"])
            if want_a and any((a.get("codec_name") or "").lower() not in want_a for a in selected_audio):
                profile_matches_source = False
                remux_reason = (
                    f"Codec de áudio de origem ({[a['codec_name'] for a in selected_audio]}) "
                    f"exige recodificação para extração em '{profile_id}' ({sorted(want_a)})."
                )

    changes: Dict[str, Any] = {}
    if reencoding:
        changes = _plan_advanced_codecs(
            prof,
            advanced,
            target_container,
            selected_video,
            selected_audio,
            allow_reencode=allow_reencode,
            encoders=available_encoders if available_encoders is not None else detect_encoders(),
        )
        option_notes.extend(changes["notes"])
        video_encoder, audio_encoder = changes["video_encoder"], changes["audio_encoder"]
        uses_copy = video_encoder in (None, "copy") and audio_encoder in (None, "copy")
        operation = "extract" if audio_only else ("remux" if uses_copy else "transcode")
        expected_v_per_stream = changes["expected_video_codecs"]
        expected_a_per_stream = changes["expected_audio_codecs"]
    elif profile_id == "remux":
        if not remux_ok:
            raise ConversionCompatibilityError(remux_reason)
        operation = "remux"
        uses_copy = True
        video_encoder = "copy" if selected_video else None
        audio_encoder = "copy" if selected_audio else None
        expected_v_per_stream = [{v["codec_name"]} for v in selected_video]
        expected_a_per_stream = [{a["codec_name"]} for a in selected_audio]
    elif profile_matches_source:
        operation = "extract" if audio_only else "remux"
        uses_copy = True
        video_encoder = "copy" if selected_video else None
        audio_encoder = "copy" if selected_audio else None
        expected_v_per_stream = [{v["codec_name"]} for v in selected_video]
        expected_a_per_stream = [{a["codec_name"]} for a in selected_audio]
    else:
        if not allow_reencode:
            raise ReencodeRequiredError(
                f"Recodificação necessária (defina allow_reencode=True): {remux_reason}"
            )
        encoders = available_encoders if available_encoders is not None else detect_encoders()
        operation = "extract" if audio_only else "transcode"
        uses_copy = False
        video_encoder = (
            _pick_encoder(
                prof["video_encoder"],
                prof.get("video_encoder_fallbacks", ()),
                encoders,
            )
            if selected_video
            else None
        )
        audio_encoder = (
            _pick_encoder(
                prof["audio_encoder"],
                prof.get("audio_encoder_fallbacks", ()),
                encoders,
            )
            if selected_audio
            else None
        )
        # D8: Odd video dimensions cannot be encoded as H.264 yuv420p while keeping source resolution
        if video_encoder == "libx264":
            for v in selected_video:
                dw, dh = v.get("display_width"), v.get("display_height")
                if (dw and dw % 2 != 0) or (dh and dh % 2 != 0):
                    raise ConversionCompatibilityError(
                        f"Dimensões ímpares ({dw}x{dh}) não são compatíveis com {target_container.upper()} "
                        f"(H.264/yuv420p) mantendo a resolução de origem. "
                        f"Use o formato alternativo MKV (sem recodificar) ou WebM."
                    )
        expected_v_per_stream = [set(prof["video_codec_names"]) for _ in selected_video]
        expected_a_per_stream = [set(prof["audio_codec_names"]) for _ in selected_audio]

    audio_filters: Dict[int, str] = {}
    playback_warnings: List[str] = []
    if uses_copy and target_container in CONTAINER_COMMON_CODECS:
        rare = sorted(
            {s["codec_name"] for s in (*selected_video, *selected_audio)} - CONTAINER_COMMON_CODECS[target_container]
        )
        if rare:
            playback_warnings.append(
                f"{', '.join(rare)} em {target_container.upper()}: muitos players não reproduzem essa combinação."
            )

    # S2: Validate & plan Opus channel layout mapping using aformat=channel_layouts=... BEFORE FFmpeg
    opus_audio_filters: Dict[int, str] = {}
    audio_channel_changes: List[Dict[str, Any]] = []
    if not uses_copy and audio_encoder == "libopus" and not advanced.get("channels"):
        for pos, a in enumerate(selected_audio):
            ch = int(a.get("channels") or 0)
            raw_layout = str(a.get("channel_layout") or "").strip().lower()
            if ch <= 0 or ch > 8:
                raise ConversionCompatibilityError(
                    f"Opus (WebM) suporta de 1 a 8 canais de áudio; a faixa #{a['index']} "
                    f"possui {ch} canais sem disposição equivalente."
                )
            if not raw_layout or raw_layout == "unknown":
                dst_layout = OPUS_UNDECLARED_LAYOUT_BY_CHANNELS.get(ch)
                if not dst_layout:
                    raise ConversionCompatibilityError(
                        f"Opus (WebM) não suporta a faixa #{a['index']} com {ch} canais sem disposição declarada."
                    )
                opus_audio_filters[pos] = f"aformat=channel_layouts={dst_layout}"
            elif raw_layout in OPUS_NATIVE_LAYOUTS:
                dst_layout = raw_layout
            elif raw_layout in OPUS_LAYOUT_REMAP:
                dst_layout = OPUS_LAYOUT_REMAP[raw_layout]
                opus_audio_filters[pos] = f"aformat=channel_layouts={dst_layout}"
            else:
                raise ConversionCompatibilityError(
                    f"Disposição de canais '{raw_layout}' na faixa #{a['index']} ({ch} canais) "
                    f"não possui mapeamento seguro suportado para Opus (WebM)."
                )
            dst_ch = OPUS_LAYOUT_CHANNELS[dst_layout]
            if dst_ch != ch:
                audio_channel_changes.append(
                    {
                        "index": a["index"],
                        "from_layout": raw_layout or None,
                        "to_layout": dst_layout,
                        "from_channels": ch,
                        "to_channels": dst_ch,
                        "note": (
                            f"Faixa de áudio #{a['index']}: canais alterados de {ch} "
                            f"({raw_layout or 'sem disposição'}) para {dst_ch} ({dst_layout}) "
                            f"para compatibilidade com Opus."
                        ),
                    }
                )

    # Build explicit -map args
    # R1: For MKV, cover art (attached_pic) is extracted to temp_dir and added via -attach,
    # NOT via -map (which would turn it into a 2nd video stream!).
    extract_covers_for_mkv: List[Dict[str, Any]] = []
    mapped_covers_for_mp4: List[Dict[str, Any]] = []
    if target_container == "mkv":
        extract_covers_for_mkv = list(selected_cover_art)
    else:
        mapped_covers_for_mp4 = list(selected_cover_art)

    map_args: List[str] = []
    for v in selected_video:
        map_args.extend(["-map", f"0:{v['index']}"])
    for cov in mapped_covers_for_mp4:
        map_args.extend(["-map", f"0:{cov['index']}"])
    for a in selected_audio:
        map_args.extend(["-map", f"0:{a['index']}"])
    for s in selected_subtitles:
        map_args.extend(["-map", f"0:{s['index']}"])
    for att in selected_attachments:
        map_args.extend(["-map", f"0:{att['index']}"])

    codec_args: List[str] = []
    if uses_copy:
        codec_args.extend(["-c", "copy"])
        if audio_only:
            codec_args.append("-vn")
        # R2: Convert incompatible text subtitle (e.g. mov_text -> srt for MKV) while keeping -c copy for A/V
        for s_pos, s in enumerate(selected_subtitles):
            t_codec = s.get("target_codec") or "copy"
            if t_codec != "copy":
                codec_args.extend([f"-c:s:{s_pos}", str(t_codec)])
    else:
        if audio_only:
            codec_args.append("-vn")
        else:
            # R1: Target ONLY main video streams with video_encoder; copy cover art streams intact!
            for v_pos in range(len(selected_video)):
                if video_encoder == "copy":
                    codec_args.extend([f"-c:v:{v_pos}", "copy"])
                    continue
                codec_args.extend(
                    video_encoder_args(
                        str(video_encoder),
                        v_pos,
                        quality=advanced.get("quality"),
                        bitrate_kbps=advanced.get("video_bitrate"),
                    )
                )
                if changes.get("video_filters", {}).get(v_pos):
                    codec_args.extend([f"-filter:v:{v_pos}", changes["video_filters"][v_pos]])
                if str(video_encoder) in ("libx265", "hevc_nvenc") and target_container == "mp4":
                    codec_args.extend([f"-tag:v:{v_pos}", "hvc1"])  # the only one Apple players open
            for c_idx in range(len(mapped_covers_for_mp4)):
                v_cov_pos = len(selected_video) + c_idx
                codec_args.extend([f"-c:v:{v_cov_pos}", "copy", f"-disposition:v:{v_cov_pos}", "attached_pic"])
        if selected_audio and audio_encoder:
            codec_args.extend(["-c:a", str(audio_encoder)])
            # S2: Use aformat=channel_layouts=<DEST> for Opus-safe named channel remapping
            audio_filters = {**opus_audio_filters, **changes.get("audio_filters", {})}
            if changes.get("normalize") is None:
                for pos in sorted(audio_filters):
                    codec_args.extend([f"-filter:a:{pos}", audio_filters[pos]])
            codec_args.extend(changes.get("audio_args", ()))
        elif not selected_audio:
            codec_args.append("-an")
            audio_filters = {}
        for s_pos, s in enumerate(selected_subtitles):
            t_codec = s.get("target_codec") or "copy"
            codec_args.extend([f"-c:s:{s_pos}", str(t_codec)])
        if selected_attachments:
            codec_args.extend(["-c:t", "copy"])

    if not selected_subtitles:
        codec_args.append("-sn")
    if not selected_attachments and not extract_covers_for_mkv:
        codec_args.append("-dn")

    if target_container in ("mp4", "m4a", "mov"):
        codec_args.extend(["-movflags", "+faststart"])

    return {
        "profile": profile_id,
        "operation": operation,
        "uses_copy": uses_copy,
        "target_container": target_container,
        "extension": f".{target_container}",
        "audio_only": audio_only,
        "video_encoder": video_encoder,
        "audio_encoder": audio_encoder,
        "selected_video": selected_video,
        "selected_audio": selected_audio,
        "selected_subtitles": selected_subtitles,
        "subtitle_conversions": subtitle_conversions,
        "audio_channel_changes": audio_channel_changes,
        "playback_warnings": playback_warnings,
        "selected_attachments": selected_attachments,
        "selected_cover_art": selected_cover_art,
        "extract_covers_for_mkv": extract_covers_for_mkv,
        "discarded_streams": discarded,
        "requires_discard_confirmation": requires_discard_confirmation,
        "expected_video_codecs": tuple(sorted(set().union(*expected_v_per_stream))) if expected_v_per_stream else (),
        "expected_audio_codecs": tuple(sorted(set().union(*expected_a_per_stream))) if expected_a_per_stream else (),
        "expected_video_codecs_per_stream": expected_v_per_stream,
        "expected_audio_codecs_per_stream": expected_a_per_stream,
        "map_args": map_args,
        "codec_args": codec_args,
        # QT-05D
        "option_notes": option_notes,
        "subtitle_files": subtitle_files,
        "copied_streams": [video_encoder == "copy"] * len(selected_video) + [audio_encoder == "copy"] * len(selected_audio),
        "expected_video": changes.get("expected_video") or [],
        "expected_audio": changes.get("expected_audio") or [],
        "normalize": changes.get("normalize"),
        "audio_filters": audio_filters,
        "hardware_fallback": bool(changes.get("hardware_fallback")),
    }


def state_missing_durations(
    source_probe: Dict[str, Any],
    plan: Dict[str, Any],
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> None:
    """Matroska does not store the duration of the last ALAC packet, and the MP4 family then leaves the end
    out of the played range: add the measured duration to the copy."""
    alac = [(pos, a) for pos, a in enumerate(plan["selected_audio"]) if a["codec_name"] == "alac"]
    if not (
        alac
        and plan["uses_copy"]
        and plan["target_container"] in ("mp4", "mov", "m4a")
        and "matroska" in source_probe["format_names"]
    ):
        return
    timings = probe_stream_timings(source_probe["path"], cancel_check=cancel_check) or {}
    for pos, a in alac:
        timing = timings.get(int(a["index"]))
        last = timing.end - max(timing.times) if timing else 0.0
        if last > 0:
            plan["codec_args"].extend([f"-bsf:a:{pos}", f"setts=duration='if(gt(DURATION,0),DURATION,ceil({last:.6f}/TB))'"])


def extract_cover_art_files(
    source_path: str | Path,
    temp_dir: Path,
    covers: Sequence[Dict[str, Any]],
    *,
    ffmpeg_bin: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Extract attached_pic cover art streams into `temp_dir` for MKV -attach (R1)."""
    if not covers:
        return []
    bin_path = ffmpeg_bin or find_ffmpeg()
    abs_src = Path(source_path).expanduser().resolve()
    extracted: List[Dict[str, Any]] = []
    for idx, cov in enumerate(covers):
        codec = str(cov.get("codec_name") or "mjpeg").lower()
        mime, ext = COVER_ART_MIME.get(codec, ("image/jpeg", "jpg"))
        out_cov = temp_dir / f"cover_{idx}.{ext}"
        cmd = [
            bin_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-n",
            "-i",
            str(abs_src),
            "-map",
            f"0:{cov['index']}",
            "-c:v",
            "copy",
            "-frames:v",
            "1",
            str(out_cov),
        ]
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30.0, check=False)
        if proc.returncode != 0 or not out_cov.exists() or out_cov.stat().st_size <= 0:
            raise MediaConversionError(f"Falha ao extrair capa (faixa #{cov['index']}): {(proc.stderr or '').strip()}")
        fname = f"cover.{ext}" if idx == 0 else f"cover_{idx}.{ext}"
        extracted.append({"path": out_cov, "mimetype": mime, "filename": fname})
    return extracted


def build_ffmpeg_command(
    source_path: str | Path,
    temp_output_path: str | Path,
    plan: Dict[str, Any],
    *,
    ffmpeg_bin: Optional[str] = None,
    mkv_cover_attachments: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[str]:
    """Assemble FFmpeg argv list (NEVER shell=True, absolute paths) with -nostdin, -n, explicit -map, and -progress pipe:1."""
    bin_path = ffmpeg_bin or find_ffmpeg()
    abs_src = Path(source_path).expanduser().resolve()
    abs_out = Path(temp_output_path).expanduser().resolve()
    cmd: List[str] = [
        bin_path,
        "-hide_banner",
        "-nostdin",
        "-n",
        # MPEG program streams (DVD, .mpg/.vob) leave most timestamps out and Matroska refuses to copy
        # such packets; genpts fills in only the missing ones.
        *(["-fflags", "+genpts"] if any(plan.get("copied_streams") or [plan.get("uses_copy")]) else []),
        "-i",
        str(abs_src),
    ]
    cmd.extend(plan["map_args"])
    cmd.extend(plan["codec_args"])
    if mkv_cover_attachments:
        base_t_idx = len(plan.get("selected_attachments") or [])
        for offset, cov in enumerate(mkv_cover_attachments):
            t_idx = base_t_idx + offset
            cmd.extend(
                [
                    "-attach",
                    str(cov["path"]),
                    f"-metadata:s:t:{t_idx}",
                    f"mimetype={cov['mimetype']}",
                    f"-metadata:s:t:{t_idx}",
                    f"filename={cov['filename']}",
                ]
            )
    cmd.extend(["-progress", "pipe:1", "-nostats", str(abs_out)])
    for sub in plan.get("subtitle_files") or []:
        cmd.extend(["-map", f"0:{sub['index']}", "-c:s", "srt", "-f", "srt", str(subtitle_temp_file(abs_out, sub))])
    return cmd


def subtitle_temp_file(temp_output_path: Path, sub: Dict[str, Any]) -> Path:
    return temp_output_path.parent / f"legenda_{sub['index']}.srt"


# --- Same-file check, free space, atomic publication ---


def get_file_identity(path: Path) -> Dict[str, int]:
    st = os.stat(path)
    return {"dev": int(st.st_dev), "ino": int(st.st_ino), "size": int(st.st_size)}


def file_matches_identity(path: Path, identity: Optional[Dict[str, Any]]) -> bool:
    if not identity or not path.exists() or path.is_symlink():
        return False
    try:
        st = os.stat(path)
        return int(st.st_dev) == int(identity["dev"]) and int(st.st_ino) == int(identity["ino"])
    except (OSError, KeyError, TypeError, ValueError):
        return False


def is_same_real_file(source_path: str | Path, destination_path: str | Path) -> bool:
    """True if source and destination refer to the same real file (direct, symlink, or hard link)."""
    src = Path(source_path).expanduser()
    dst = Path(destination_path).expanduser()
    try:
        if src.resolve() == dst.resolve():
            return True
    except OSError:
        pass
    if src.exists() and dst.exists():
        try:
            if os.path.samefile(src, dst):
                return True
        except OSError:
            pass
    return False


def check_source_ne_destination(source_path: str | Path, destination_path: str | Path) -> None:
    """Refuse when source and destination point to the same real file (including symlinks & hard links)."""
    if is_same_real_file(source_path, destination_path):
        raise SameSourceDestinationError(
            f"Destino não pode ser igual ao arquivo de origem: {destination_path}"
        )


def _linux_renameat2_noreplace(src: Path, dst: Path) -> None:
    """Atomic rename without overwrite on Linux via renameat2(RENAME_NOREPLACE=1)."""
    if platform.system() != "Linux":
        raise OSError(errno.ENOSYS, "renameat2 is Linux-only")
    libc_name = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(libc_name, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        raise OSError(errno.ENOSYS, "renameat2 unavailable in libc")
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    AT_FDCWD = -100
    RENAME_NOREPLACE = 1
    rc = fn(AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), RENAME_NOREPLACE)
    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), str(dst))
        raise OSError(err, os.strerror(err), str(src), None, str(dst))


def _atomic_publish_single(src: Path, dst: Path) -> str:
    """Publish `src` to `dst` in a single atomic non-overwriting operation."""
    if platform.system() == "Windows":
        os.rename(src, dst)
        return "os.rename"

    try:
        os.link(src, dst)
        return "os.link"
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)):
            raise
        if platform.system() == "Linux":
            _linux_renameat2_noreplace(src, dst)
            return "renameat2"
        raise AtomicPublishUnsupportedError(
            f"O volume de destino não suporta publicação atômica sem sobrescrita ({exc})."
        ) from exc


def test_atomic_publish_support(dest_dir: str | Path) -> str:
    """Test whether `dest_dir` supports atomic non-overwriting publication using probe files."""
    d = Path(dest_dir).expanduser()
    if not d.exists() or not d.is_dir():
        raise AtomicPublishUnsupportedError(f"Pasta de destino não existe ou não é diretório: {d}")

    probe_id = uuid.uuid4().hex[:12]
    p_src = d / f".qt_atomic_probe_src_{probe_id}"
    p_exist = d / f".qt_atomic_probe_exist_{probe_id}"
    p_dst = d / f".qt_atomic_probe_dst_{probe_id}"
    try:
        p_src.write_bytes(b"probe-src")
        p_exist.write_bytes(b"probe-exist")

        collision_blocked = False
        try:
            _atomic_publish_single(p_src, p_exist)
        except FileExistsError:
            collision_blocked = True
        except Exception as exc:
            raise AtomicPublishUnsupportedError(
                f"A pasta de destino '{d}' não suporta publicação atômica sem sobrescrita: {exc}"
            ) from exc

        if not collision_blocked or p_exist.read_bytes() != b"probe-exist":
            raise AtomicPublishUnsupportedError(
                f"A pasta de destino '{d}' sobrescreveu o arquivo de teste; publicação atômica não é segura."
            )

        try:
            method = _atomic_publish_single(p_src, p_dst)
        except Exception as exc:
            raise AtomicPublishUnsupportedError(
                f"A pasta de destino '{d}' falhou no teste de publicação atômica: {exc}"
            ) from exc

        if not p_dst.exists():
            raise AtomicPublishUnsupportedError(
                f"A pasta de destino '{d}' não publicou o arquivo de teste corretamente."
            )
        return method
    finally:
        for p in (p_src, p_exist, p_dst):
            try:
                if p.exists() or p.is_symlink():
                    p.unlink()
            except OSError:
                pass


def check_free_space(dest_dir: str | Path, required_bytes: int) -> int:
    """Verify free space in `dest_dir` before running FFmpeg. Returns available bytes."""
    usage = shutil.disk_usage(str(dest_dir))
    avail = int(usage.free)
    req = max(0, int(required_bytes))
    if avail < req:
        raise InsufficientDiskSpaceError(
            f"Espaço livre insuficiente em '{dest_dir}': disponível {avail} bytes, "
            f"mínimo estimado {req} bytes."
        )
    return avail


def estimate_required_bytes(probe: Dict[str, Any], plan: Dict[str, Any]) -> int:
    """Informative space estimate before starting conversion."""
    src_size = int(probe.get("size_bytes") or 0)
    if plan.get("audio_only"):
        return max(1_048_576, min(src_size, max(2_097_152, src_size // 2)))
    return max(2_097_152, int(src_size * 1.1))


# --- Exclusive temp dir & verified cleanup / recovery ---


def create_exclusive_temp_dir(dest_dir: Path, job_id: str) -> Tuple[Path, str]:
    """Create an exclusive temp directory inside `dest_dir` with a random token file."""
    token = uuid.uuid4().hex
    safe_jid = re.sub(r"[^A-Za-z0-9_-]", "", str(job_id))[:12] or "job"
    temp_dir = dest_dir / f"{TEMP_DIR_PREFIX}{safe_jid}_{token[:12]}"
    temp_dir.mkdir(mode=0o700, exist_ok=False)
    token_file = temp_dir / TEMP_TOKEN_FILENAME
    token_file.write_text(token, encoding="utf-8")
    return temp_dir, token


def cleanup_temp_dir_verified(temp_dir_path: str | Path, expected_token: str) -> Dict[str, Any]:
    """Follow section 9 'Limpeza e recuperação' table strictly."""
    p = Path(temp_dir_path)
    if not p.exists() and not p.is_symlink():
        return {"removed": False, "warning": None}
    if p.is_symlink():
        return {
            "removed": False,
            "warning": f"Pasta temporária '{p}' foi substituída por link simbólico; preservada sem alteração.",
        }
    if not p.is_dir():
        return {
            "removed": False,
            "warning": f"Caminho temporário '{p}' não é um diretório real; preservado sem alteração.",
        }
    token_file = p / TEMP_TOKEN_FILENAME
    if token_file.is_symlink() or not token_file.is_file():
        return {
            "removed": False,
            "warning": f"Pasta temporária '{p}' não contém o código de verificação; preservada sem alteração.",
        }
    try:
        actual = token_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return {
            "removed": False,
            "warning": f"Não foi possível ler o código da pasta temporária '{p}': {exc}; preservada.",
        }
    if not expected_token or actual != expected_token:
        return {
            "removed": False,
            "warning": f"Pasta temporária '{p}' possui código divergente; preservada sem alteração.",
        }
    shutil.rmtree(p)
    return {"removed": True, "warning": None}


def recover_conversion_artifacts(conversion_state: Dict[str, Any]) -> Dict[str, Any]:
    """Apply Section 9 'Limpeza e recuperação' rules after an executor crash. NEVER deletes final path."""
    warnings: List[str] = []
    intended = conversion_state.get("intended_output_path")
    identity = conversion_state.get("artifact_identity")
    temp_dir = conversion_state.get("temp_dir")
    temp_token = conversion_state.get("temp_token") or ""

    published_verified = False
    published_path = None
    if intended and identity:
        intended_p = Path(str(intended))
        if file_matches_identity(intended_p, identity):
            published_verified = True
            published_path = str(intended_p)
        elif intended_p.exists() or intended_p.is_symlink():
            warnings.append(
                f"Arquivo final '{intended_p}' pertence a terceiros (identidade diferente); preservado sem alteração."
            )

    if published_path:
        try:
            publish_subtitle_files(Path(published_path), conversion_state.get("subtitle_files") or [])
        except (OSError, MediaConversionError) as exc:
            warnings.append(f"Legenda não salva: {exc}")

    temp_removed = False
    if temp_dir:
        c_res = cleanup_temp_dir_verified(temp_dir, temp_token)
        temp_removed = bool(c_res["removed"])
        if c_res["warning"]:
            warnings.append(str(c_res["warning"]))

    return {
        "published_verified": published_verified,
        "published_path": published_path,
        "temp_removed": temp_removed,
        "warnings": warnings,
    }


def _next_collision_candidate(dest_dir: Path, stem: str, ext: str, attempt: int) -> Path:
    if attempt == 0:
        return dest_dir / f"{stem}{ext}"
    return dest_dir / f"{stem} ({attempt}){ext}"


def publish_artifact_atomically(
    temp_file: Path,
    *,
    source_path: Path,
    dest_dir: Path,
    stem: str,
    ext: str,
    on_collision: str = "rename",
    artifact_identity: Optional[Dict[str, Any]] = None,
    before_attempt_callback: Optional[Callable[[Path], None]] = None,
    max_attempts: int = 1000,
) -> Path:
    """Publish `temp_file` into `dest_dir` atomically without ever overwriting existing files.

    - D3(a): invokes `before_attempt_callback(candidate)` BEFORE each atomic publish attempt
      so the exact intended candidate path + identity are persisted before the syscall.
    - D5: when `candidate` is the same real file as `source_path` (direct, symlink, or hard link):
      with `on_collision='rename'`, skips to the next free name without touching source;
      with `on_collision='fail'`, raises SameSourceDestinationError.
    """
    if on_collision not in ("rename", "fail"):
        raise ValueError(f"on_collision inválido: {on_collision!r}")

    identity = artifact_identity or get_file_identity(temp_file)

    for attempt in range(max_attempts):
        candidate = _next_collision_candidate(dest_dir, stem, ext, attempt)
        if is_same_real_file(source_path, candidate):
            if on_collision == "fail":
                raise SameSourceDestinationError(
                    f"Destino não pode ser igual ao arquivo de origem: {candidate}"
                )
            continue

        if on_collision == "rename" and (candidate.exists() or candidate.is_symlink()):
            if file_matches_identity(candidate, identity):
                return candidate
            continue

        if before_attempt_callback is not None:
            before_attempt_callback(candidate)

        try:
            _atomic_publish_single(temp_file, candidate)
            return candidate
        except FileExistsError:
            if file_matches_identity(candidate, identity):
                return candidate
            if on_collision == "fail":
                raise DestinationExistsError(
                    f"Arquivo de destino já existe e on_collision='fail': {candidate}"
                )
            continue

    raise DestinationExistsError(
        f"Não foi possível encontrar nome livre em '{dest_dir}' após {max_attempts} tentativas."
    )


def publish_subtitle_files(published_path: Path, subtitle_files: Sequence[Dict[str, Any]]) -> List[str]:
    """Publish the extracted subtitles beside the converted file, with its name: aula.mp4 -> aula.por.srt.

    Never overwrites: a taken name becomes "aula.por (1).srt". Files already published are skipped."""
    saved = []
    for sub in subtitle_files:
        temp_file = Path(str(sub["temp_file"]))
        if temp_file.is_file():
            saved.append(
                str(
                    publish_artifact_atomically(
                        temp_file,
                        source_path=published_path,
                        dest_dir=published_path.parent,
                        stem=f"{published_path.stem}.{sub['name']}",
                        ext=".srt",
                    )
                )
            )
    return saved


# --- Loudness (contract section 9: measured by FFmpeg, up to 1 LU from the target) ---


def measure_loudness(
    path: str | Path,
    stream_index: int,
    *,
    filters: str = "",
    cancel_check: Optional[Callable[[], bool]] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Optional[Tuple[float, float]]:
    """(integrated loudness in LUFS, true peak in dBTP) of one audio stream after `filters`; None for silence."""
    chain = ",".join(f for f in (filters, "loudnorm=print_format=json") if f)
    cmd = [find_ffmpeg(), "-hide_banner", "-nostdin", "-i", str(Path(path).expanduser().resolve()),
           "-map", f"0:{stream_index}", "-af", chain, "-progress", "pipe:1", "-nostats", "-f", "null", "-"]
    tail = run_ffmpeg_conversion(
        cmd, source_duration=None, cancel_check=cancel_check, progress_callback=progress_callback
    )["stderr_tail"]
    found = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", tail)
    if not found:
        raise MediaConversionError("Não foi possível medir o volume do áudio.")
    data = json.loads(found.group(0))
    loudness, peak = float(data["input_i"]), float(data["input_tp"])
    return (loudness, peak) if loudness > -70 else None


def add_normalization(
    source_path: str | Path,
    plan: Dict[str, Any],
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> List[Optional[float]]:
    """Put in the plan the gain that takes each audio stream to the target; returns the loudness found before.

    A single gain keeps the dynamics. When it would push the peaks over the limit they are held, which also
    lowers the loudness: the result is then measured again and the gain corrected, before encoding anything."""
    target = plan.get("normalize")
    if target is None:
        return []

    def _measure(index: int, filters: str) -> Optional[Tuple[float, float]]:
        return measure_loudness(
            source_path, index, filters=filters, cancel_check=cancel_check, progress_callback=progress_callback
        )

    before: List[Optional[float]] = []
    for pos, a in enumerate(plan["selected_audio"]):
        base = plan["audio_filters"].get(pos, "")
        found = _measure(a["index"], base)
        before.append(found[0] if found else None)
        chain = base
        if found:
            gain = float(target) - found[0]
            limited = found[1] + gain > -1.5
            for _attempt in range(6):
                parts = [base, f"volume={gain:.2f}dB"]
                if limited:
                    parts.append(f"alimiter=limit={PEAK_LIMIT}:level=false:latency=true")
                chain = ",".join(p for p in parts if p)
                if not limited:
                    break
                reached = _measure(a["index"], chain)
                missing = float(target) - reached[0] if reached else 0.0
                if abs(missing) <= LOUDNESS_TOLERANCE / 5:
                    break
                gain += missing
            else:
                raise ConversionCompatibilityError(
                    f"O áudio tem picos altos demais para chegar a {target:g} LUFS sem distorcer. Escolha um volume menor."
                )
        if chain:
            plan["codec_args"].extend([f"-filter:a:{pos}", chain])
    return before


# --- FFmpeg execution & output validation ---


def validate_subtitle_file(path: Path) -> None:
    """Extracted subtitle: with text and in time order (contract section 9)."""
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    last, cues = -1.0, 0
    for block in re.split(r"\n\s*\n", text.strip()):
        stamp = re.search(r"(\d+):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d+)", block)
        if not stamp or not block[stamp.end():].strip():
            continue
        h1, m1, s1, f1, h2, m2, s2, f2 = stamp.groups()
        start = int(h1) * 3600 + int(m1) * 60 + float(f"{s1}.{f1}")
        end = int(h2) * 3600 + int(m2) * 60 + float(f"{s2}.{f2}")
        if start < last or end < start:
            raise MediaConversionError("A legenda extraída tem tempos fora de ordem.")
        last, cues = start, cues + 1
    if not cues:
        raise MediaConversionError("A legenda extraída está vazia.")


def _check_requested_changes(plan: Dict[str, Any], out_probe: Dict[str, Any]) -> None:
    """Audio options in the output. Video size and rate are compared with the source, in the caller."""
    for idx, (want, got) in enumerate(zip(plan.get("expected_audio") or [], out_probe["audio_streams"])):
        for key, label in (("channels", "canais"), ("sample_rate", "Hz")):
            if want[key] and got.get(key) != want[key]:
                raise MediaConversionError(
                    f"A faixa de áudio #{idx} saiu com {got.get(key)} {label}, e o pedido foi {want[key]}."
                )


def validate_loudness(
    output_path: Path,
    out_probe: Dict[str, Any],
    plan: Dict[str, Any],
    before: Sequence[Optional[float]],
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> List[Optional[float]]:
    """Loudness of each output stream; raises when it is more than 1 LU from the target. Silence has none."""
    after: List[Optional[float]] = []
    for idx, (a, was) in enumerate(zip(out_probe["audio_streams"], before)):
        found = measure_loudness(output_path, a["index"], cancel_check=cancel_check) if was is not None else None
        after.append(found[0] if found else None)
        if was is not None and (not found or abs(found[0] - plan["normalize"]) > LOUDNESS_TOLERANCE):
            raise MediaConversionError(
                f"O volume da faixa #{idx} ficou em {found[0] if found else '-inf'} LUFS, e o pedido foi {plan['normalize']:g}."
            )
    return after


def validate_converted_output(
    output_path: Path,
    source_probe: Dict[str, Any],
    plan: Dict[str, Any],
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Validate the converted file with FFprobe BEFORE atomic publication (contract section 9; D1, D2, D7, S1, S3)."""
    if not output_path.exists() or output_path.stat().st_size <= 0:
        raise MediaConversionError("Arquivo convertido está vazio ou ausente.")

    out_probe = probe_media(output_path)

    if not _output_container_matches(output_path, out_probe, plan["target_container"]):
        raise MediaConversionError(
            f"Contêiner inesperado na saída: obtido '{out_probe['format_name']}', "
            f"esperado '{plan['target_container']}'."
        )

    if plan["audio_only"]:
        if not out_probe["has_audio"]:
            raise MediaConversionError("Saída de extração de áudio não contém faixa de áudio válida.")
        if out_probe["has_video"]:
            raise MediaConversionError("Saída de extração de áudio contém faixa de vídeo inesperada.")
    else:
        if not out_probe["has_video"]:
            raise MediaConversionError("Saída de vídeo não contém faixa de vídeo válida.")
        if plan["selected_audio"] and not out_probe["has_audio"]:
            raise MediaConversionError("Saída perdeu a faixa de áudio esperada.")

    # D7 & S3: Exact stream counts (video, audio, subtitle, regular attachments, cover art)
    if len(out_probe["video_streams"]) != len(plan["selected_video"]):
        raise MediaConversionError(
            f"Quantidade de faixas de vídeo divergente: obtido {len(out_probe['video_streams'])}, "
            f"esperado {len(plan['selected_video'])}."
        )
    if len(out_probe["audio_streams"]) != len(plan["selected_audio"]):
        raise MediaConversionError(
            f"Quantidade de faixas de áudio divergente: obtido {len(out_probe['audio_streams'])}, "
            f"esperado {len(plan['selected_audio'])}."
        )
    expected_subs = plan.get("selected_subtitles") or []
    if len(out_probe["subtitle_streams"]) != len(expected_subs):
        raise MediaConversionError(
            f"Quantidade de faixas de legenda divergente: obtido {len(out_probe['subtitle_streams'])}, "
            f"esperado {len(expected_subs)}."
        )
    out_attachments = [a for a in out_probe["attachment_streams"] if a["type"] == "attachment"]
    expected_atts = plan.get("selected_attachments") or []
    if len(out_attachments) != len(expected_atts):
        raise MediaConversionError(
            f"Quantidade de anexos divergente: obtido {len(out_attachments)}, "
            f"esperado {len(expected_atts)}."
        )
    out_covers = [a for a in out_probe["attachment_streams"] if a["type"] == "attached_pic"]
    expected_covers = plan.get("selected_cover_art") or []
    if len(out_covers) != len(expected_covers):
        raise MediaConversionError(
            f"Quantidade de capas divergente: obtido {len(out_covers)}, "
            f"esperado {len(expected_covers)}."
        )

    expected_v_list = plan.get("expected_video_codecs_per_stream") or []
    for idx, (out_v, allowed_v) in enumerate(zip(out_probe["video_streams"], expected_v_list)):
        if allowed_v and out_v["codec_name"] not in allowed_v:
            raise MediaConversionError(
                f"Codec inesperado na faixa de vídeo #{idx}: obtido '{out_v['codec_name']}', "
                f"esperado {sorted(allowed_v)}."
            )

    expected_a_list = plan.get("expected_audio_codecs_per_stream") or []
    for idx, (out_a, allowed_a) in enumerate(zip(out_probe["audio_streams"], expected_a_list)):
        if allowed_a and out_a["codec_name"] not in allowed_a:
            raise MediaConversionError(
                f"Codec inesperado na faixa de áudio #{idx}: obtido '{out_a['codec_name']}', "
                f"esperado {sorted(allowed_a)}."
            )

    # S1, REV-01, REV-02: source and output are both measured by their packets, in any case: metadata may be
    # stale, nominal (Matroska frame rate) or hide a truncated stream.
    def _packets_of(path: str | Path, streams: Sequence[Dict[str, Any]]) -> List[Optional[PacketTiming]]:
        packets = probe_stream_timings(path, cancel_check=cancel_check)
        if packets is None:
            raise MediaConversionError(f"Não foi possível ler o conteúdo de '{Path(path).name}' para conferir a conversão.")
        return [packets.get(int(st["index"])) for st in streams]

    planned = _planned_streams(plan)
    source_packets = _packets_of(source_probe["path"], planned)
    output_packets = _packets_of(output_path, [*out_probe["video_streams"], *out_probe["audio_streams"]])

    # D1 & D7: Displayed dimensions (accounting for rotation) and average FPS (for CFR sources)
    if not plan["audio_only"]:
        for idx, (src_v, out_v) in enumerate(zip(plan["selected_video"], out_probe["video_streams"])):
            src_dw, src_dh = src_v.get("display_width") or src_v.get("width"), src_v.get("display_height") or src_v.get("height")
            wanted = (plan.get("expected_video") or [{}] * (idx + 1))[idx]
            if wanted.get("size"):
                src_dw, src_dh = wanted["size"]
            out_dw, out_dh = out_v.get("display_width") or out_v.get("width"), out_v.get("display_height") or out_v.get("height")
            if src_dw and src_dh and (out_dw != src_dw or out_dh != src_dh):
                raise MediaConversionError(
                    f"Resolução exibida alterada inesperadamente na faixa #{idx}: "
                    f"esperado {src_dw}x{src_dh}, saída {out_dw}x{out_dh}."
                )
            if wanted.get("fps") or not src_v.get("is_vfr"):
                src_fps = wanted.get("fps") or src_v.get("avg_fps")
                out_fps = out_v.get("avg_fps")
                if src_fps is not None and src_fps > 0 and out_fps is not None and out_fps > 0:
                    fps_tol = max(FPS_TOLERANCE_MIN, FPS_TOLERANCE_RATIO * float(src_fps))
                    if abs(float(out_fps) - float(src_fps)) > fps_tol:
                        # Matroska declares a nominal rate even for variable-rate video, and MP4 may omit the
                        # last frame duration: the rate really found in the packets decides.
                        src_fps = wanted.get("fps") or _frame_rate(source_packets[idx]) or src_fps
                        out_fps = _frame_rate(output_packets[idx]) or out_fps
                    if abs(float(out_fps) - float(src_fps)) > fps_tol:
                        raise MediaConversionError(
                            f"Taxa de quadros (FPS) alterada na faixa #{idx}: "
                            f"esperado {src_fps:.2f} fps, saída {out_fps:.2f} fps (tolerância {fps_tol:.2f} fps)."
                        )

    _check_requested_changes(plan, out_probe)

    n_video = len(planned) - len(plan["selected_audio"])
    mismatch = _find_content_mismatch(
        source_packets,
        output_packets,
        [f"vídeo #{i}" for i in range(n_video)] + [f"áudio #{i}" for i in range(len(planned) - n_video)],
        copied=plan.get("copied_streams") or [bool(plan["uses_copy"])] * len(planned),
    )
    if mismatch:
        raise MediaConversionError(mismatch)

    return out_probe


def _summarize_ffmpeg_error(stderr_lines: Sequence[str], returncode: int) -> str:
    """Produce a concise, user-readable error summary preferring specific root-cause lines over generic wrappers."""
    noise_prefixes = ("frame=", "lsize=", "video:", "audio:", "subtitle:", "global headers:", "muxing overhead:")
    generic_substrings = (
        "task finished",
        "terminating thread",
        "error sending frames",
        "could not open encoder before eof",
        "nothing was written",
        "error while opening encoder",
    )
    error_keywords = (
        "error",
        "invalid",
        "failed",
        "could not",
        "not divisible",
        "unsupported",
        "no such",
        "cannot",
        "unable",
        "permission",
        "corrupt",
        "missing",
        "unrecognized",
        "not found",
        "no space",
        "incompatible",
    )

    cleaned: List[str] = []
    for line in stderr_lines:
        raw = line.strip()
        if not raw:
            continue
        short = re.sub(r"^\[[^\]]+@\s*0x[0-9a-fA-F]+\]\s*", "", raw).strip()
        low = short.lower()
        if not short or low == "conversion failed!" or low.startswith(noise_prefixes) or low.startswith("qavg:"):
            continue
        cleaned.append(short)

    # First pass: prefer a specific root-cause error line (skipping generic wrapper lines)
    chosen = None
    generic_fallback = None
    for s in reversed(cleaned):
        low = s.lower()
        if any(k in low for k in error_keywords):
            if any(g in low for g in generic_substrings):
                if generic_fallback is None:
                    generic_fallback = s
            else:
                chosen = s
                break
    if chosen is None:
        chosen = generic_fallback or (cleaned[-1] if cleaned else None)

    if chosen:
        if len(chosen) > 160:
            chosen = chosen[:157] + "..."
        return f"Falha na conversão pelo FFmpeg (código {returncode}): {chosen}"
    return f"Falha na conversão pelo FFmpeg (código {returncode}). Consulte o log para detalhes."


# "Stream #0:0 -> #0:0 (mpeg4 (native) -> h264 (h264_nvenc))": the encoder FFmpeg really opened.
_STREAM_MAPPING = re.compile(r"Stream #\d+:\d+ -> #0:(\d+) \(.* -> (\w+) \((\S+)\)\)")


def run_ffmpeg_conversion(
    cmd: Sequence[str],
    *,
    source_duration: Optional[float],
    cancel_check: Optional[Callable[[], bool]] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    log_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Run FFmpeg with non-blocking stdout (-progress pipe:1) and stderr readers,
    registering the child process group for cancel/shutdown/crash recovery."""
    if cancel_check and cancel_check():
        raise ConversionCancelledError("Conversão cancelada antes de iniciar o FFmpeg.")

    proc = subprocess.Popen(
        list(cmd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    if not register_child(proc, record_in_db=True):
        stop_child(proc, timeout=5.0)
        raise ConversionCancelledError("Conversão interrompida durante o encerramento.")

    stderr_lines: List[str] = []
    encoders_used: Dict[int, str] = {}
    out_time_s = [0.0]

    def _read_stdout():
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key == "out_time_us":
                    try:
                        us = int(val)
                        if us >= 0:
                            out_time_s[0] = us / 1_000_000.0
                    except ValueError:
                        pass
                elif key == "out_time_ms" and out_time_s[0] == 0.0:
                    try:
                        ms = int(val)
                        if ms >= 0:
                            out_time_s[0] = ms / 1_000_000.0
                    except ValueError:
                        pass
                elif key == "progress":
                    if progress_callback:
                        if source_duration is not None and source_duration > 0:
                            pct = min(99.0, max(0.0, (out_time_s[0] / float(source_duration)) * 100.0))
                            progress_callback(
                                {
                                    "stage": "convert",
                                    "percent": round(pct, 1),
                                    "indeterminate": False,
                                    "out_time_seconds": round(out_time_s[0], 2),
                                    "duration_seconds": round(float(source_duration), 2),
                                }
                            )
                        else:
                            progress_callback(
                                {
                                    "stage": "convert",
                                    "percent": None,
                                    "indeterminate": True,
                                    "out_time_seconds": round(out_time_s[0], 2),
                                    "message": "Convertendo...",
                                }
                            )
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def _read_stderr():
        assert proc.stderr is not None
        try:
            for raw_line in iter(proc.stderr.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    mapped = _STREAM_MAPPING.search(line)
                    if mapped:
                        stream, codec, name = mapped.groups()
                        encoders_used[int(stream)] = codec if name == "native" else name
                    stderr_lines.append(line)
                    if len(stderr_lines) > 200:
                        del stderr_lines[:-200]
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_read_stdout, name="convert-ffmpeg-stdout", daemon=True)
    t_err = threading.Thread(target=_read_stderr, name="convert-ffmpeg-stderr", daemon=True)
    t_out.start()
    t_err.start()

    cancelled = False
    try:
        while proc.poll() is None:
            if cancel_check and cancel_check():
                cancelled = True
                stop_child(proc, timeout=5.0)
                break
            time.sleep(0.1)
    finally:
        if proc.poll() is None:
            stop_child(proc, timeout=5.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        unregister_child(proc)

    stderr_text = "\n".join(stderr_lines[-30:])
    if cancelled:
        raise ConversionCancelledError("Conversão cancelada.")

    if proc.returncode != 0:
        if log_callback and stderr_text:
            log_callback(f"FFmpeg stderr:\n{stderr_text}")
        low = stderr_text.lower()
        if "no space left on device" in low or "disk full" in low:
            raise InsufficientDiskSpaceError("Disco cheio durante a conversão.")
        raise MediaConversionError(_summarize_ffmpeg_error(stderr_lines, int(proc.returncode)))

    if log_callback:
        log_callback("FFmpeg concluído com sucesso.")
    return {"returncode": 0, "stderr_tail": stderr_text, "encoders_used": encoders_used}
