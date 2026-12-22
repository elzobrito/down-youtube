"""Toolkit-agnostic Media Conversion service & ('convert', 2) executor (contract section 9; K-01 to K-04).

Never imports tkinter, PySide6, TranscriberWorker, Whisper, yt-dlp, Ollama, or RAG.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.history import record_conversion_history
from app.job_options import JobOptionsError, snapshot_convert_options, validate_convert_options
from app.models import Job
from config import assert_write_allowed
from core.media_converter import (
    AUDIO_CODECS,
    CONTAINER_ENCODE_CODECS,
    QUALITY_LEVELS,
    SIMPLE_PROFILES,
    VIDEO_CODECS,
    AtomicPublishUnsupportedError,
    ConversionCancelledError,
    ConversionCompatibilityError,
    DestinationExistsError,
    DiscardStreamsConfirmationError,
    InsufficientDiskSpaceError,
    MediaConversionError,
    ReencodeRequiredError,
    SameSourceDestinationError,
    add_normalization,
    build_ffmpeg_command,
    check_hardware_encoder,
    check_free_space,
    check_source_ne_destination,
    cleanup_temp_dir_verified,
    create_exclusive_temp_dir,
    detect_encoders,
    estimate_required_bytes,
    extract_cover_art_files,
    get_file_identity,
    is_same_real_file,
    plan_conversion,
    probe_media,
    publish_artifact_atomically,
    publish_subtitle_files,
    resolve_expected_duration,
    run_ffmpeg_conversion,
    state_missing_durations,
    subtitle_temp_file,
    test_atomic_publish_support,
    validate_converted_output,
    validate_loudness,
    validate_subtitle_file,
)
from database import (
    JobOwnershipLostError,
    create_batch_row,
    ensure_database_ready,
    get_job_cancel_requested,
    insert_job,
    update_job_result_json_owned,
)


# Advanced options (QT-05D), kept under "advanced" in the job options. Everything is optional; what is left at
# its default is not stored. Which of them fit a format and a file is decided by plan_conversion().
_HARDWARE = tuple(name for _label, _software, hardware in VIDEO_CODECS.values() for name in hardware)
_CHOICES: Dict[str, tuple] = {
    "tracks": ("first", "all"),
    "video_codec": tuple(VIDEO_CODECS),
    "quality": QUALITY_LEVELS,
    "hwaccel": ("off", "auto", *_HARDWARE),
    "audio_codec": tuple(AUDIO_CODECS),
    "channels": (1, 2),
    "sample_rate": (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 88200, 96000),
    "subtitles": ("copy", "none", "extract"),
}
_RANGES: Dict[str, tuple] = {  # lowest, highest, whole number?
    "max_height": (120, 4320, True),
    "fps": (1, 120, False),
    "video_bitrate": (50, 200000, True),
    "audio_bitrate": (32, 640, True),
    "normalize": (-70, -5, False),
}
_DEFAULTS = {"tracks": "first", "hwaccel": "off", "subtitles": "copy", "normalize": "off"}


def validate_advanced_options(advanced: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate the advanced options and drop those left at the default."""
    if advanced is None:
        return {}
    if not isinstance(advanced, dict):
        raise JobOptionsError("As opções avançadas devem ser um dicionário.")
    out: Dict[str, Any] = {}
    for key, value in advanced.items():
        if key not in _CHOICES and key not in _RANGES:
            raise JobOptionsError(f"Opção avançada desconhecida: {key}")
        if value is None or value == _DEFAULTS.get(key):
            continue
        if key in _CHOICES:
            if isinstance(value, bool) or value not in _CHOICES[key]:
                raise JobOptionsError(f"Valor inválido para {key}: {value!r}. Aceitos: {list(_CHOICES[key])}")
        else:
            low, high, whole = _RANGES[key]
            if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)) or not low <= value <= high:
                raise JobOptionsError(f"Valor inválido para {key}: {value!r}. Vai de {low} a {high}.")
        out[key] = value
    if out.get("quality") and out.get("video_bitrate"):
        raise JobOptionsError("Escolha a qualidade ou a taxa do vídeo, não as duas.")
    return out


def _validate(options: Dict[str, Any], *, freeze: bool = False) -> Dict[str, Any]:
    simple = dict(options or {})
    advanced = validate_advanced_options(simple.pop("advanced", None))
    out = (snapshot_convert_options if freeze else validate_convert_options)(simple)
    return {**out, "advanced": advanced} if advanced else out


def advanced_choices(profile: str) -> Dict[str, Any]:
    """Codecs that can be chosen in each format, as (code, name)."""
    video, audio = CONTAINER_ENCODE_CODECS.get(str(SIMPLE_PROFILES[profile]["container"]), ((), ()))
    return {
        "video_codecs": [(code, VIDEO_CODECS[code][0]) for code in video],
        "audio_codecs": [(code, AUDIO_CODECS[code][0]) for code in audio],
    }


def hardware_encoders() -> List[Dict[str, Any]]:
    """Hardware encoders with the result of a short real conversion. Takes about a second the first time."""
    return [
        {"encoder": name, "codec": codec, "problem": check_hardware_encoder(name)}
        for codec, (_label, _software, hardware) in VIDEO_CODECS.items()
        for name in hardware
    ]


def list_profiles() -> List[Dict[str, Any]]:
    """Return available simple-mode conversion profiles (QT-05B)."""
    out: List[Dict[str, Any]] = []
    for pid in ("mp4", "mkv", "webm", "mp3", "m4a", "wav", "flac", "remux"):
        p = SIMPLE_PROFILES[pid]
        out.append(
            {
                "id": p["id"],
                "label": p["label"],
                "container": p["container"],
                "extension": p["extension"],
                "audio_only": bool(p["audio_only"]),
                "supports_remux": bool(p["supports_remux"]),
                "video_encoder": p["video_encoder"],
                "audio_encoder": p["audio_encoder"],
            }
        )
    return out


def analyze_media(path: str | Path) -> Dict[str, Any]:
    """Analyze a media file with FFprobe JSON and return metadata + installed encoders."""
    probe = probe_media(path)
    encoders = sorted(detect_encoders())
    return {
        **probe,
        "installed_encoders_count": len(encoders),
    }


def suggest_operation(
    path: str | Path,
    *,
    target_profile: str = "remux",
    target_container: Optional[str] = None,
    audio_stream_index: Optional[int] = None,
    video_stream_index: Optional[int] = None,
    advanced: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Suggest the best operation for `path`: prefers remux (-c copy) whenever it satisfies the request,
    and reports discarded streams + whether discard confirmation is required (D6)."""
    probe = probe_media(path)
    base_opts = {
        "profile": str(target_profile or "remux").strip().lower(),
        "target_container": target_container,
        "allow_reencode": False,
        "audio_stream_index": audio_stream_index,
        "video_stream_index": video_stream_index,
        "confirm_discard_streams": True,
        "advanced": validate_advanced_options(advanced),
    }
    source_tracks = {
        kind: [
            {"codec": st["codec_name"], "language": st.get("language"), "channels": st.get("channels")}
            for st in probe[f"{kind}_streams"]
        ]
        for kind in ("video", "audio", "subtitle")
    }
    reason = "Troca de contêiner/extração sem recodificar (-c copy) atende ao pedido."
    try:
        try:
            plan = plan_conversion(probe, base_opts, enforce_discard_confirmation=False)
        except ReencodeRequiredError as exc:
            reason = str(exc)
            plan = plan_conversion(probe, {**base_opts, "allow_reencode": True}, enforce_discard_confirmation=False)
    except ConversionCompatibilityError as exc:
        return {
            "suggested_operation": None,
            "uses_copy": False,
            "requires_reencode": False,
            "compatible": False,
            "target_container": target_container,
            "discarded_streams": [],
            "requires_discard_confirmation": False,
            "subtitle_conversions": [],
            "audio_channel_changes": [],
            "playback_warnings": [],
            "expected_streams": None,
            "option_notes": [],
            "subtitle_files": [],
            "video_encoder": None,
            "variable_fps": None,
            "source_tracks": source_tracks,
            "reason": str(exc),
        }
    return {
        "suggested_operation": plan["operation"],
        "uses_copy": bool(plan["uses_copy"]),
        "requires_reencode": not plan["uses_copy"],
        "compatible": True,
        "target_container": plan["target_container"],
        "discarded_streams": plan["discarded_streams"],
        "requires_discard_confirmation": bool(plan["requires_discard_confirmation"]),
        "subtitle_conversions": list(plan.get("subtitle_conversions") or []),
        "audio_channel_changes": list(plan.get("audio_channel_changes") or []),
        "playback_warnings": list(plan.get("playback_warnings") or []),
        "expected_streams": {
            "video": len(plan["selected_video"]),
            "audio": len(plan["selected_audio"]),
            "subtitle": len(plan["selected_subtitles"]),
            "attachment": len(plan["selected_attachments"]),
            "cover_art": len(plan["selected_cover_art"]),
        },
        "option_notes": list(plan["option_notes"]),
        "subtitle_files": [sub["name"] for sub in plan["subtitle_files"]],
        "video_encoder": plan["video_encoder"],
        "variable_fps": next((v["avg_fps"] for v in plan["selected_video"] if v["is_vfr"]), None),
        "source_tracks": source_tracks,
        "reason": reason,
    }


def _resolve_output_stem_and_ext(
    input_path: Path,
    *,
    profile: str,
    target_container: Optional[str] = None,
    output_name: Optional[str] = None,
) -> tuple[str, str]:
    """Compute (stem, ext) removing ONLY the target format extension from output_name (D4)."""
    prof = SIMPLE_PROFILES[profile]
    if profile == "remux":
        cont = (target_container or "").strip().lower().lstrip(".")
        if not cont:
            src_ext = input_path.suffix.lstrip(".").lower()
            cont = "mkv" if src_ext == "mp4" else "mp4"
        ext = f".{cont}"
    else:
        ext = str(prof["extension"])

    if output_name:
        clean = Path(output_name).name.strip()
        if clean.lower().endswith(ext.lower()) and len(clean) > len(ext):
            stem = clean[: -len(ext)]
        else:
            stem = clean or input_path.stem or "output"
    else:
        stem = input_path.stem or "output"
    return stem, ext


def predict_output_path(
    input_path: str | Path,
    *,
    output_dir: str | Path,
    profile: str,
    target_container: Optional[str] = None,
    output_name: Optional[str] = None,
    on_collision: str = "rename",
) -> Path:
    """Predict the final output path before enqueueing/executing (shares _resolve_output_stem_and_ext)."""
    validated = validate_convert_options(
        {
            "profile": profile,
            "target_container": target_container,
            "output_dir": str(output_dir),
            "output_name": output_name,
            "on_collision": on_collision,
        }
    )
    src = Path(input_path).expanduser().resolve()
    dest_dir = Path(validated["output_dir"]).expanduser()
    stem, ext = _resolve_output_stem_and_ext(
        src,
        profile=validated["profile"],
        target_container=validated.get("target_container"),
        output_name=validated.get("output_name"),
    )
    candidate = dest_dir / f"{stem}{ext}"
    if validated["on_collision"] == "rename":
        attempt = 0
        while candidate.exists() or candidate.is_symlink() or is_same_real_file(src, candidate):
            attempt += 1
            candidate = dest_dir / f"{stem} ({attempt}){ext}"
    return candidate


def _prepare_and_validate_dest_dir(dest_dir: Path) -> Path:
    dest_dir = assert_write_allowed(dest_dir, operation="conversion_output_dir")
    dest_dir.mkdir(parents=True, exist_ok=True)
    test_atomic_publish_support(dest_dir)
    return dest_dir


def enqueue_conversion(
    input_path: str | Path,
    *,
    options: Dict[str, Any],
    batch_id: Optional[str] = None,
    position: Optional[int] = None,
    auto_start: bool = True,
    job_id: Optional[str] = None,
    validate_source_exists: bool = True,
) -> str:
    """Validate frozen options + atomic destination support and enqueue ONE ('convert', 2) job.

    Always stores an absolute path for input_value (prevents '-x.mp4' being parsed as an option).
    """
    ensure_database_ready()
    src = Path(input_path).expanduser().resolve()
    if validate_source_exists and (not src.exists() or not src.is_file()):
        raise MediaConversionError(f"Arquivo de origem não encontrado: {src}")

    frozen = _validate(options, freeze=True)
    dest_dir = _prepare_and_validate_dest_dir(Path(frozen["output_dir"]).expanduser())
    frozen["output_dir"] = str(dest_dir)

    stem, ext = _resolve_output_stem_and_ext(
        src,
        profile=frozen["profile"],
        target_container=frozen.get("target_container"),
        output_name=frozen.get("output_name"),
    )
    intended = dest_dir / f"{stem}{ext}"
    if frozen["on_collision"] == "fail":
        check_source_ne_destination(src, intended)

    jid = job_id or str(uuid.uuid4())
    insert_job(
        jid,
        "local",
        str(src),
        status="queued",
        options_json=json.dumps(frozen, ensure_ascii=False),
        kind="convert",
        contract_version=2,
        batch_id=batch_id,
        position=position,
    )
    if auto_start:
        from app.jobs import start_worker_loop

        start_worker_loop()
    return jid


def enqueue_conversion_batch(
    input_paths: Sequence[str | Path],
    *,
    options: Dict[str, Any],
    title: Optional[str] = None,
    auto_start: bool = True,
) -> Dict[str, Any]:
    """Create a batch and enqueue ONE ('convert', 2) job per file."""
    ensure_database_ready()
    paths = [Path(p).expanduser().resolve() for p in input_paths if str(p).strip()]
    if not paths:
        raise ValueError("Lista de arquivos para conversão está vazia.")

    frozen = _validate(options, freeze=True)
    dest_dir = _prepare_and_validate_dest_dir(Path(frozen["output_dir"]).expanduser())
    frozen["output_dir"] = str(dest_dir)

    batch_id = str(uuid.uuid4())
    create_batch_row(batch_id, title=title or f"Conversão ({len(paths)} itens)", state="active")

    job_ids: List[str] = []
    for idx, p in enumerate(paths):
        jid = enqueue_conversion(
            p,
            options=frozen,
            batch_id=batch_id,
            position=idx,
            auto_start=False,
            validate_source_exists=False,
        )
        job_ids.append(jid)

    if auto_start:
        from app.jobs import start_worker_loop

        start_worker_loop()

    return {"batch_id": batch_id, "job_ids": job_ids, "count": len(job_ids)}


class _ConvertJobCanceller:
    """Minimal in-memory canceller compatible with app.jobs.signal_active_worker_cancel."""

    def __init__(self) -> None:
        self._ev = threading.Event()

    def cancelar(self) -> None:
        self._ev.set()

    @property
    def is_cancelled(self) -> bool:
        return self._ev.is_set()


def execute_conversion_job(job: Job) -> Dict[str, Any]:
    """Execute a ('convert', 2) job without ever touching TranscriberWorker, Whisper, videos, transcriptions, or RAG."""
    from app.jobs import (
        append_log,
        clear_active_job_canceller,
        set_active_job_canceller,
        update_progress,
    )

    started_mono = time.monotonic()
    canceller = _ConvertJobCanceller()
    set_active_job_canceller(job.id, canceller)

    source_path = Path(job.input_value).expanduser().resolve()
    exec_pid = job.executor_pid
    exec_started = job.executor_started_at

    def _is_cancelled() -> bool:
        if canceller.is_cancelled:
            return True
        try:
            if get_job_cancel_requested(job.id):
                canceller.cancelar()
                return True
        except Exception:
            pass
        return False

    def _persist_state(payload: Dict[str, Any]) -> None:
        if exec_pid is not None and exec_started:
            update_job_result_json_owned(
                job.id,
                payload,
                executor_pid=exec_pid,
                executor_started_at=exec_started,
            )

    temp_dir: Optional[Path] = None
    temp_token: str = ""
    published_path: Optional[Path] = None
    opts: Dict[str, Any] = {}
    plan: Optional[Dict[str, Any]] = None
    src_probe: Optional[Dict[str, Any]] = None
    out_probe: Optional[Dict[str, Any]] = None

    try:
        if job.kind != "convert" or int(job.contract_version or 0) != 2:
            raise MediaConversionError(
                f"Executor de conversão recebeu trabalho incompatível: kind={job.kind!r}, v={job.contract_version!r}"
            )
        if _is_cancelled():
            raise ConversionCancelledError("Conversão cancelada antes de iniciar.")

        raw_opts = job.options if isinstance(job.options, dict) else {}
        opts = _validate(raw_opts)
        if not opts.get("output_dir"):
            opts = _validate(opts, freeze=True)

        dest_dir = assert_write_allowed(Path(opts["output_dir"]).expanduser(), operation="conversion_output_dir")
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Re-test atomic publication support right before execution (contract section 9.1)
        publish_method = test_atomic_publish_support(dest_dir)
        append_log(job.id, f"Destino verificado para publicação atômica ({publish_method}): {dest_dir}")

        if not source_path.exists() or not source_path.is_file():
            raise MediaConversionError(f"Arquivo de origem não encontrado: {source_path}")

        src_probe = probe_media(source_path)
        plan = plan_conversion(src_probe, opts)

        if plan["discarded_streams"]:
            append_log(
                job.id,
                f"Aviso: faixas descartadas na conversão ({len(plan['discarded_streams'])}): "
                f"{plan['discarded_streams']}",
            )
        for sc in plan.get("subtitle_conversions") or []:
            append_log(job.id, f"Aviso de legenda: {sc['note']}")
        for ch_info in plan.get("audio_channel_changes") or []:
            append_log(job.id, f"Aviso de áudio: {ch_info['note']}")
        for note in plan.get("playback_warnings") or []:
            append_log(job.id, f"Aviso de reprodução: {note}")
        for note in plan["option_notes"]:
            append_log(job.id, f"Opções avançadas: {note}")

        # S1, D2 & R3: Resolve per-stream relative ends ONLY from audio/video streams going to output
        expected_duration = resolve_expected_duration(src_probe, plan, cancel_check=_is_cancelled)

        # Check free space before creating temp dir or launching FFmpeg
        req_bytes = estimate_required_bytes(src_probe, plan)
        check_free_space(dest_dir, req_bytes)

        stem, ext = _resolve_output_stem_and_ext(
            source_path,
            profile=opts["profile"],
            target_container=opts.get("target_container"),
            output_name=opts.get("output_name"),
        )
        intended_path = dest_dir / f"{stem}{ext}"
        if opts["on_collision"] == "fail":
            check_source_ne_destination(source_path, intended_path)
            for sub in plan["subtitle_files"]:
                if (dest_dir / f"{stem}.{sub['name']}.srt").exists():
                    raise DestinationExistsError(f"Já existe uma legenda com o nome {stem}.{sub['name']}.srt.")

        # Create exclusive temp directory inside destination with random token
        temp_dir, temp_token = create_exclusive_temp_dir(dest_dir, job.id)
        temp_file = temp_dir / f"output{ext}"

        conv_state: Dict[str, Any] = {
            "temp_dir": str(temp_dir),
            "temp_token": temp_token,
            "temp_file": str(temp_file),
            "intended_output_path": str(intended_path),
            "on_collision": opts["on_collision"],
            "artifact_identity": None,
        }
        _persist_state({"conversion_state": conv_state})

        # R1: Extract cover art into temp_dir when publishing to MKV (-attach)
        mkv_covers = extract_cover_art_files(
            source_path,
            temp_dir,
            plan.get("extract_covers_for_mkv") or [],
        )

        def _run(current: Dict[str, Any]) -> tuple[List[Optional[float]], Dict[int, str]]:
            state_missing_durations(src_probe, current, cancel_check=_is_cancelled)
            if current["normalize"] is not None:
                append_log(job.id, f"Medindo o volume (alvo {current['normalize']:g} LUFS)")
            loudness = add_normalization(
                source_path,
                current,
                cancel_check=_is_cancelled,
                progress_callback=lambda p: update_progress(job.id, {**p, "message": "Medindo o volume..."}),
            )
            cmd = build_ffmpeg_command(source_path, temp_file, current, mkv_cover_attachments=mkv_covers)
            append_log(job.id, f"Iniciando conversão ({current['operation']}, perfil={opts['profile']})")
            if opts.get("advanced"):
                append_log(job.id, f"Argumentos de codificação: {' '.join(current['codec_args'])}")
            result = run_ffmpeg_conversion(
                cmd,
                source_duration=expected_duration,
                cancel_check=_is_cancelled,
                progress_callback=lambda p: update_progress(job.id, p),
                log_callback=lambda m: append_log(job.id, m),
            )
            return loudness, (result or {}).get("encoders_used") or {}

        hardware_failure = None
        try:
            loudness_before, encoders_used = _run(plan)
        except (ConversionCancelledError, InsufficientDiskSpaceError):
            raise
        except MediaConversionError as exc:
            if not plan["hardware_fallback"]:
                raise
            # "auto": the card passed the short test but refused this file (size, sessions in use...).
            hardware_failure = f"{plan['video_encoder']} falhou neste arquivo; refeito no processador. {exc}"
            append_log(job.id, f"Aceleração: {hardware_failure}")
            for leftover in (temp_file, *(subtitle_temp_file(temp_file, sub) for sub in plan["subtitle_files"])):
                leftover.unlink(missing_ok=True)
            plan = plan_conversion(src_probe, {**opts, "advanced": {**opts["advanced"], "hwaccel": "off"}})
            loudness_before, encoders_used = _run(plan)

        video_encoder_used = encoders_used.get(0) if plan["selected_video"] else None
        if plan["video_encoder"] not in (None, "copy") and video_encoder_used:
            append_log(job.id, f"Codificador de vídeo usado: {video_encoder_used}")
            if video_encoder_used != plan["video_encoder"]:
                raise MediaConversionError(
                    f"O FFmpeg usou {video_encoder_used}, e o pedido foi {plan['video_encoder']}."
                )

        if _is_cancelled():
            raise ConversionCancelledError("Conversão cancelada antes da publicação.")

        # Validate output with FFprobe BEFORE publishing
        out_probe = validate_converted_output(
            temp_file,
            src_probe,
            plan,
            cancel_check=_is_cancelled,
        )
        loudness_after = validate_loudness(temp_file, out_probe, plan, loudness_before, cancel_check=_is_cancelled)
        if None in loudness_before:
            append_log(job.id, "Volume: há áudio sem som; esse ficou como estava")
        for sub in plan["subtitle_files"]:
            validate_subtitle_file(subtitle_temp_file(temp_file, sub))
        artifact_identity = get_file_identity(temp_file)

        # Persist artifact identity BEFORE publishing
        conv_state["artifact_identity"] = artifact_identity
        conv_state["subtitle_files"] = [
            {"name": sub["name"], "temp_file": str(subtitle_temp_file(temp_file, sub))} for sub in plan["subtitle_files"]
        ]
        _persist_state({"conversion_state": conv_state})

        # Optional hook for deterministic crash/interruption tests
        _before_publish_hook(job.id, conv_state)

        if _is_cancelled():
            raise ConversionCancelledError("Conversão cancelada imediatamente antes da publicação.")

        # D3(a): Persist the EXACT candidate path + identity BEFORE EVERY atomic publish attempt!
        def _record_candidate_before_publish(candidate_path: Path) -> None:
            conv_state["intended_output_path"] = str(candidate_path)
            _persist_state({"conversion_state": conv_state})

        # Publish atomically without overwrite
        published_path = publish_artifact_atomically(
            temp_file,
            source_path=source_path,
            dest_dir=dest_dir,
            stem=stem,
            ext=ext,
            on_collision=opts["on_collision"],
            artifact_identity=artifact_identity,
            before_attempt_callback=_record_candidate_before_publish,
        )

        # === POINT OF NO RETURN (D3b): file is PUBLISHED! ===
        # Post-publish DB/cleanup errors MUST NEVER flip this conversion into 'failed' or lose published_path.
        conv_state["intended_output_path"] = str(published_path)
        try:
            _persist_state({"conversion_state": conv_state, "output_file": str(published_path)})
        except Exception as exc:
            append_log(job.id, f"Aviso pós-publicação ao gravar estado: {exc}")

        # Optional hook for post-publish crash tests
        _after_publish_hook(job.id, conv_state)

        subtitle_files: List[str] = []
        try:
            subtitle_files = publish_subtitle_files(published_path, conv_state["subtitle_files"])
        except Exception as exc:
            append_log(job.id, f"Aviso: legenda não salva: {exc}")

        # Clean up verified temp dir (NEVER touches published_path!)
        try:
            clean_res = cleanup_temp_dir_verified(temp_dir, temp_token)
            if clean_res.get("warning"):
                append_log(job.id, f"Aviso na limpeza: {clean_res['warning']}")
        except Exception as exc:
            append_log(job.id, f"Aviso pós-publicação na limpeza: {exc}")
        temp_dir = None

        elapsed = round(time.monotonic() - started_mono, 3)
        update_progress(
            job.id,
            {
                "stage": "convert",
                "percent": 100.0,
                "indeterminate": False,
                "message": "Conversão concluída",
            },
        )

        details = {
            "profile": opts["profile"],
            "target_container": plan["target_container"],
            "operation": plan["operation"],
            "uses_copy": bool(plan["uses_copy"]),
            "video_codec": out_probe["video_streams"][0]["codec_name"] if out_probe["video_streams"] else None,
            "audio_codec": out_probe["audio_streams"][0]["codec_name"] if out_probe["audio_streams"] else None,
            "duration_seconds": out_probe.get("duration"),
            "source_size_bytes": src_probe.get("size_bytes"),
            "output_size_bytes": out_probe.get("size_bytes"),
            "discarded_streams": plan["discarded_streams"],
            "subtitle_conversions": list(plan.get("subtitle_conversions") or []),
            "audio_channel_changes": list(plan.get("audio_channel_changes") or []),
            "playback_warnings": list(plan.get("playback_warnings") or []),
        }
        if opts.get("advanced"):
            details.update(
                {
                    "advanced": opts["advanced"],
                    "video_encoder": video_encoder_used,
                    "hardware_failure": hardware_failure,
                    "option_notes": plan["option_notes"],
                    "subtitle_files": subtitle_files,
                    "loudness": [list(pair) for pair in zip(loudness_before, loudness_after)],
                }
            )
        try:
            record_conversion_history(
                input_path=str(source_path),
                status="sucesso",
                output_file=str(published_path),
                job_id=job.id,
                processing_time_seconds=elapsed,
                details=details,
            )
        except Exception as exc:
            append_log(job.id, f"Aviso pós-publicação ao gravar histórico: {exc}")

        append_log(job.id, f"Conversão publicada em: {published_path}")
        return {
            "status": "done",
            "outcome": "converted",
            "expanded_count": 1,
            "results": [
                {
                    "output_file": str(published_path),
                    "conversion_state": conv_state,
                    "details": details,
                }
            ],
        }

    except JobOwnershipLostError:
        if published_path is not None:
            return {
                "status": "done",
                "outcome": "converted",
                "expanded_count": 1,
                "results": [{"output_file": str(published_path)}],
            }
        if temp_dir is not None and temp_token:
            try:
                cleanup_temp_dir_verified(temp_dir, temp_token)
            except Exception:
                pass
        raise

    except ConversionCancelledError as exc:
        if temp_dir is not None and temp_token:
            c_res = cleanup_temp_dir_verified(temp_dir, temp_token)
            if c_res.get("warning"):
                append_log(job.id, f"Aviso na limpeza: {c_res['warning']}")
        elapsed = round(time.monotonic() - started_mono, 3)
        try:
            record_conversion_history(
                input_path=str(source_path),
                status="cancelado",
                output_file=None,
                error_message=str(exc),
                job_id=job.id,
                processing_time_seconds=elapsed,
                details={"profile": opts.get("profile"), "target_container": opts.get("target_container")},
            )
        except Exception:
            pass
        return {
            "status": "cancelled",
            "expanded_count": 1,
            "error_message": str(exc),
        }

    except Exception as exc:
        if published_path is not None:
            append_log(job.id, f"Aviso pós-publicação: {exc}")
            return {
                "status": "done",
                "outcome": "converted",
                "expanded_count": 1,
                "results": [{"output_file": str(published_path)}],
            }
        if temp_dir is not None and temp_token:
            try:
                c_res = cleanup_temp_dir_verified(temp_dir, temp_token)
                if c_res.get("warning"):
                    append_log(job.id, f"Aviso na limpeza: {c_res['warning']}")
            except Exception:
                pass
        elapsed = round(time.monotonic() - started_mono, 3)
        try:
            record_conversion_history(
                input_path=str(source_path),
                status="erro_conversao",
                output_file=None,
                error_message=str(exc),
                job_id=job.id,
                processing_time_seconds=elapsed,
                details={
                    "profile": opts.get("profile"),
                    "target_container": opts.get("target_container"),
                    "operation": plan["operation"] if plan else None,
                },
            )
        except Exception:
            pass
        append_log(job.id, f"Erro na conversão: {exc}")
        return {
            "status": "failed",
            "expanded_count": 1,
            "error_message": str(exc),
        }

    finally:
        clear_active_job_canceller(job.id, canceller)


def _before_publish_hook(job_id: str, conversion_state: Dict[str, Any]) -> None:
    """No-op hook invoked right before atomic publication (for deterministic tests)."""
    return None


def _after_publish_hook(job_id: str, conversion_state: Dict[str, Any]) -> None:
    """No-op hook invoked right after atomic publication and before temp cleanup (for deterministic tests)."""
    return None
