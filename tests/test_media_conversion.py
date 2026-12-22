"""QT-05B acceptance & publication tests (contract section 9; PLAN section E; K-01, K-02).

Uses real FFmpeg/FFprobe on short synthetic media generated per test in isolated temp dirs.
"""

from __future__ import annotations

import ast
import errno
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.conversion as conv_mod
import app.jobs as jobs_mod
import core.media_converter as mc
import database
from app.history import build_reprocess_request, list_history
from app.job_options import JobOptionsError, snapshot_convert_options, validate_convert_options
from config import Config, DATA_DIR_ENV_VAR
from database import (
    fail_orphan_running_jobs,
    init_database,
    insert_job,
    update_job_fields,
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_synthetic_avi(path: Path, *, duration: float = 2.0, width: int = 320, height: int = 180) -> Path:
    """Generate a real short AVI with MPEG-4 video + PCM audio."""
    ffmpeg = mc.find_ffmpeg()
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size={width}x{height}:rate=24",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration}",
        "-c:v",
        "mpeg4",
        "-c:a",
        "pcm_s16le",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Failed to create synthetic AVI: {res.stderr}"
    return path


def _make_synthetic_mp4(
    path: Path,
    *,
    duration: float = 2.0,
    width: int = 320,
    height: int = 180,
    with_audio: bool = True,
    two_audio_tracks: bool = False,
) -> Path:
    """Generate a real short MP4 (H.264 + AAC, or video-only, or dual-audio)."""
    ffmpeg = mc.find_ffmpeg()
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size={width}x{height}:rate=24",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
    if two_audio_tracks:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=880:duration={duration}"])

    cmd.extend(["-map", "0:v:0"])
    if with_audio:
        cmd.extend(["-map", "1:a:0"])
    if two_audio_tracks:
        cmd.extend(["-map", "2:a:0"])

    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "96k"])
    else:
        cmd.append("-an")
    cmd.append(str(path))

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Failed to create synthetic MP4: {res.stderr}"
    return path


def _db_table_counts() -> Dict[str, int]:
    conn = sqlite3.connect(str(Config().db_path))
    try:
        return {
            t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in ("videos", "transcriptions", "rag_index_jobs")
        }
    finally:
        conn.close()


@pytest.fixture
def iso_conv(tmp_path, monkeypatch):
    iso = tmp_path / "iso_conv"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)
    Config._instance = None
    database._db_initialized_path = None
    init_database()
    jobs_mod.set_process_function(None)
    jobs_mod.stop_worker_loop(timeout=2.0)
    if hasattr(jobs_mod, "_stop_event"):
        jobs_mod._stop_event.clear()
    yield tmp_path, iso
    jobs_mod.stop_worker_loop(timeout=3.0)
    jobs_mod.set_process_function(None)
    Config._instance = None


# ===========================================================================
# 1. Architecture, layers & options validation
# ===========================================================================


def test_conversion_modules_import_no_tk_qt_whisper_or_rag():
    """Contract §1 & §9: app/conversion.py and core/media_converter.py never import UI, Whisper, or RAG."""
    forbidden = (
        "tkinter",
        "PySide6",
        "PyQt5",
        "PyQt6",
        "core.worker",
        "core.transcriber",
        "core.downloader",
        "core.rag_bridge",
        "yt_dlp",
    )
    for rel in ("app/conversion.py", "core/media_converter.py"):
        tree = ast.parse(Path(rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(
                        alias.name == f or alias.name.startswith(f + ".") for f in forbidden
                    ), (rel, alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not any(
                    mod == f or mod.startswith(f + ".") for f in forbidden
                ), (rel, mod)


def test_convert_options_validation_freezes_and_rejects_advanced_or_overwrite(iso_conv):
    """Contract §4 & §9: simple profiles validated, on_collision forbids overwrite, advanced options rejected."""
    _tmp, iso = iso_conv
    profiles = conv_mod.list_profiles()
    assert {p["id"] for p in profiles} == {"mp4", "mkv", "webm", "mp3", "m4a", "wav", "flac", "remux"}

    # Overwrite is strictly forbidden
    with pytest.raises(JobOptionsError, match="sobrescrita"):
        validate_convert_options({"profile": "mp4", "on_collision": "overwrite"})

    # Advanced / out-of-scope options rejected with clear explanation
    for adv_key, adv_val in [
        ("crf", 18),
        ("hwaccel", "cuda"),
        ("normalize", True),
        ("extract_subtitles", True),
        ("resolution", "1280x720"),
        ("fps", 30),
        ("custom_args", ["-preset", "slow"]),
    ]:
        with pytest.raises(JobOptionsError, match="avançada"):
            validate_convert_options({"profile": "mp4", adv_key: adv_val})

    # Path traversal in output_name rejected
    with pytest.raises(JobOptionsError, match="sem pastas"):
        validate_convert_options({"profile": "mp4", "output_name": "../escape.mp4"})

    # Snapshot freezes output_dir
    out_dir = iso / "out_freeze"
    frozen = snapshot_convert_options({"profile": "mp4", "output_dir": str(out_dir), "allow_reencode": True})
    assert frozen["output_dir"] == str(out_dir)
    assert frozen["on_collision"] == "rename"
    assert frozen["allow_reencode"] is True


# ===========================================================================
# 2. PLAN acceptance table (real FFmpeg & FFprobe)
# ===========================================================================


def test_accept_avi_to_mp4_h264_aac_preserves_resolution_duration_and_source_hash(iso_conv):
    """PLAN row 1: AVI (MPEG-4 + PCM) -> MP4 (H.264 + AAC), dimensions & duration verified,
    source hash unchanged, videos/transcriptions/RAG untouched, history recorded."""
    _tmp, iso = iso_conv
    src = _make_synthetic_avi(iso / "sample_in.avi", duration=2.0, width=320, height=180)
    src_hash_before = _sha256(src)
    out_dir = iso / "converted"

    # Without allow_reencode -> refused with explanation
    jid_refused = conv_mod.enqueue_conversion(
        src,
        options={"profile": "mp4", "output_dir": str(out_dir), "allow_reencode": False},
        auto_start=True,
    )
    j_ref = jobs_mod.wait_job(jid_refused, timeout=30.0)
    assert j_ref.status == "failed"
    assert "allow_reencode" in (j_ref.error_message or "")

    # With allow_reencode=True -> succeeds
    jid = conv_mod.enqueue_conversion(
        src,
        options={"profile": "mp4", "output_dir": str(out_dir), "allow_reencode": True},
        auto_start=True,
    )
    job = jobs_mod.wait_job(jid, timeout=60.0)
    assert job.status == "done", f"Conversion failed: {job.error_message}"
    assert job.outcome == "converted"

    out_path = Path(job.results[0]["output_file"])
    assert out_path.exists() and out_path.suffix == ".mp4"

    probe = mc.probe_media(out_path)
    assert probe["video_streams"][0]["codec_name"] == "h264"
    assert probe["audio_streams"][0]["codec_name"] == "aac"
    assert probe["video_streams"][0]["width"] == 320
    assert probe["video_streams"][0]["height"] == 180
    assert abs(probe["duration"] - 2.0) <= 0.5

    assert _sha256(src) == src_hash_before
    assert _db_table_counts() == {"videos": 0, "transcriptions": 0, "rag_index_jobs": 0}

    hist = list_history(operation="convert", status="sucesso")
    assert hist["total"] == 1
    assert hist["items"][0]["job_id"] == jid
    assert hist["items"][0]["output_file"] == str(out_path)
    assert hist["items"][0]["details"]["profile"] == "mp4"


def test_accept_mp4_to_mp3_wav_m4a_flac_and_no_audio_diagnostic(iso_conv):
    """PLAN row 2: MP4 -> MP3, WAV, M4A, FLAC (audio-only, selected audio track);
    video without audio produces specific diagnostic."""
    _tmp, iso = iso_conv
    src_dual = _make_synthetic_mp4(iso / "dual_audio.mp4", duration=1.5, with_audio=True, two_audio_tracks=True)
    src_silent = _make_synthetic_mp4(iso / "silent.mp4", duration=1.5, with_audio=False)
    out_dir = iso / "audio_out"

    for profile, expected_codec in [("mp3", "mp3"), ("wav", "pcm_s16le"), ("m4a", "aac"), ("flac", "flac")]:
        # m4a on AAC source can copy without allow_reencode!
        allow_re = profile != "m4a"
        jid = conv_mod.enqueue_conversion(
            src_dual,
            options={
                "profile": profile,
                "output_dir": str(out_dir),
                "allow_reencode": allow_re,
                "audio_stream_index": 1,  # explicitly select 2nd audio track
            },
            auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=60.0)
        assert job.status == "done", f"Profile {profile} failed: {job.error_message}"
        out_p = Path(job.results[0]["output_file"])
        pr = mc.probe_media(out_p)
        assert pr["has_audio"] and not pr["has_video"]
        assert len(pr["audio_streams"]) == 1
        assert pr["audio_streams"][0]["codec_name"] == expected_codec
        if profile == "m4a":
            assert job.results[0]["details"]["uses_copy"] is True

    # Video without audio -> specific diagnostic
    jid_silent = conv_mod.enqueue_conversion(
        src_silent,
        options={"profile": "mp3", "output_dir": str(out_dir), "allow_reencode": True},
        auto_start=True,
    )
    j_sil = jobs_mod.wait_job(jid_silent, timeout=30.0)
    assert j_sil.status == "failed"
    assert "faixa de áudio" in (j_sil.error_message or "").lower()
    assert _db_table_counts() == {"videos": 0, "transcriptions": 0, "rag_index_jobs": 0}


def test_accept_mp4_to_mkv_remux_copy_and_incompatible_blocked(iso_conv):
    """PLAN row 3 & K-02: MP4 -> MKV remux uses -c copy, preserves streams & codecs,
    suggest_operation recommends remux, incompatible container blocked with explanation."""
    _tmp, iso = iso_conv
    src_mp4 = _make_synthetic_mp4(iso / "remux_src.mp4", duration=1.5)
    src_hash = _sha256(src_mp4)
    out_dir = iso / "remux_out"

    suggestion = conv_mod.suggest_operation(src_mp4, target_profile="remux", target_container="mkv")
    assert suggestion["compatible"] is True
    assert suggestion["uses_copy"] is True
    assert suggestion["suggested_operation"] == "remux"

    # Verify command uses -c copy and explicit -map
    probe = mc.probe_media(src_mp4)
    plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": "mkv"})
    cmd = mc.build_ffmpeg_command(src_mp4, out_dir / "tmp.mkv", plan)
    assert "-c" in cmd and "copy" in cmd
    assert "-map" in cmd and "-nostdin" in cmd and "-n" in cmd

    # Execute real remux job
    jid = conv_mod.enqueue_conversion(
        src_mp4,
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
        auto_start=True,
    )
    job = jobs_mod.wait_job(jid, timeout=30.0)
    assert job.status == "done", f"Remux failed: {job.error_message}"
    out_mkv = Path(job.results[0]["output_file"])
    out_probe = mc.probe_media(out_mkv)
    assert out_probe["video_streams"][0]["codec_name"] == "h264"
    assert out_probe["audio_streams"][0]["codec_name"] == "aac"
    assert _sha256(src_mp4) == src_hash

    # Incompatible remux: H.264+AAC -> WebM must be blocked with explanation
    bad_sug = conv_mod.suggest_operation(src_mp4, target_profile="remux", target_container="webm")
    assert bad_sug["compatible"] is False
    assert "compatível" in bad_sug["reason"].lower()

    jid_bad = conv_mod.enqueue_conversion(
        src_mp4,
        options={"profile": "remux", "target_container": "webm", "output_dir": str(out_dir)},
        auto_start=True,
    )
    j_bad = jobs_mod.wait_job(jid_bad, timeout=30.0)
    assert j_bad.status == "failed"
    assert "compatível" in (j_bad.error_message or "").lower()

    # Also test WebM transcode with allow_reencode=True
    jid_webm = conv_mod.enqueue_conversion(
        src_mp4,
        options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True},
        auto_start=True,
    )
    j_webm = jobs_mod.wait_job(jid_webm, timeout=90.0)
    assert j_webm.status == "done", f"WebM transcode failed: {j_webm.error_message}"
    webm_probe = mc.probe_media(Path(j_webm.results[0]["output_file"]))
    assert webm_probe["video_streams"][0]["codec_name"] in ("vp9", "vp8")
    assert webm_probe["audio_streams"][0]["codec_name"] in ("opus", "vorbis")


def test_accept_batch_duplicate_names_spaces_accents_invalid_item_and_reprocess(iso_conv):
    """PLAN row 5: Batch with duplicate basenames, spaces, accents, and invalid file:
    zero overwrites, per-item error, coherent counts, valid outputs, and reprocess only chosen item."""
    _tmp, iso = iso_conv
    dir_a = iso / "pasta A"
    dir_b = iso / "pasta B"
    dir_a.mkdir()
    dir_b.mkdir()
    out_dir = iso / "saída lote"

    f1 = _make_synthetic_mp4(dir_a / "vídeo aula 01.mp4", duration=1.2)
    f2 = _make_synthetic_mp4(dir_b / "vídeo aula 01.mp4", duration=1.2)  # duplicate basename!
    f_bad = dir_a / "corrompido ação.mp4"
    f_bad.write_bytes(b"not-a-valid-media-file")

    batch = conv_mod.enqueue_conversion_batch(
        [f1, f_bad, f2],
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir), "on_collision": "rename"},
        auto_start=True,
    )
    assert batch["count"] == 3

    finished = [jobs_mod.wait_job(jid, timeout=60.0) for jid in batch["job_ids"]]
    statuses = [j.status for j in finished]
    assert statuses == ["done", "failed", "done"], f"Unexpected batch statuses: {statuses}"

    out1 = Path(finished[0].results[0]["output_file"])
    out2 = Path(finished[2].results[0]["output_file"])
    assert out1.exists() and out2.exists()
    assert out1 != out2, "Duplicate names in batch overwrote each other!"
    assert out1.name == "vídeo aula 01.mkv"
    assert out2.name == "vídeo aula 01 (1).mkv"

    # History has 3 entries (2 sucesso, 1 erro_conversao), and reprocess works on chosen item
    hist_ok = list_history(operation="convert", status="sucesso")
    hist_err = list_history(operation="convert", status="erro_conversao")
    assert hist_ok["total"] == 2
    assert hist_err["total"] == 1

    reproc = build_reprocess_request(hist_ok["items"][0]["id"])
    assert reproc["available"] is True
    assert reproc["operation"] == "convert"
    assert reproc["on_collision"] == "rename"
    assert reproc["profile"] == "remux"


def test_accept_isolation_without_whisper_network_ytdlp_ollama_or_rag(iso_conv, monkeypatch):
    """PLAN row 7: Conversion succeeds with socket/network, Whisper, yt-dlp, and RAG completely unavailable."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "iso_only.mp4", duration=1.2)
    out_dir = iso / "iso_out"

    def _no_net(*_a, **_k):
        raise RuntimeError("Network disabled in isolation test")

    monkeypatch.setattr(socket, "create_connection", _no_net)
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    monkeypatch.setitem(sys.modules, "core.worker", None)
    monkeypatch.setitem(sys.modules, "core.transcriber", None)

    jid = conv_mod.enqueue_conversion(
        src,
        options={"profile": "wav", "output_dir": str(out_dir), "allow_reencode": True},
        auto_start=True,
    )
    job = jobs_mod.wait_job(jid, timeout=30.0)
    assert job.status == "done", f"Isolated conversion failed: {job.error_message}"
    assert Path(job.results[0]["output_file"]).exists()
    assert _db_table_counts() == {"videos": 0, "transcriptions": 0, "rag_index_jobs": 0}


def test_accept_transcribe_and_convert_same_queue_never_two_running(iso_conv, monkeypatch):
    """Transcription and conversion share the same queue and NEVER run two jobs concurrently."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "shared_q.mp4", duration=1.0)
    out_dir = iso / "shared_out"

    active_lock = threading.Lock()
    running_now = {"n": 0, "max": 0}
    ran_kinds = []

    orig_conv = jobs_mod.REGISTERED_EXECUTORS[("convert", 2)]

    def _tracked_transcribe(job):
        with active_lock:
            running_now["n"] += 1
            running_now["max"] = max(running_now["max"], running_now["n"])
        try:
            time.sleep(0.25)
            ran_kinds.append((job.id, job.kind))
            return {"status": "done", "outcome": "transcribed", "expanded_count": 1}
        finally:
            with active_lock:
                running_now["n"] -= 1

    def _tracked_convert(job):
        with active_lock:
            running_now["n"] += 1
            running_now["max"] = max(running_now["max"], running_now["n"])
        try:
            res = orig_conv(job)
            ran_kinds.append((job.id, job.kind))
            return res
        finally:
            with active_lock:
                running_now["n"] -= 1

    monkeypatch.setitem(jobs_mod.REGISTERED_EXECUTORS, ("transcribe", 2), _tracked_transcribe)
    monkeypatch.setitem(jobs_mod.REGISTERED_EXECUTORS, ("convert", 2), _tracked_convert)

    t_id = jobs_mod.create_job(path=str(src), auto_start=False)
    c_id = conv_mod.enqueue_conversion(
        src,
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
        auto_start=False,
    )
    jobs_mod.start_worker_loop()

    jt = jobs_mod.wait_job(t_id, timeout=30.0)
    jc = jobs_mod.wait_job(c_id, timeout=30.0)
    assert jt.status == "done" and jc.status == "done"
    assert running_now["max"] == 1, f"Two jobs ran concurrently! max={running_now['max']}"
    assert {k for _, k in ran_kinds} == {"transcribe", "convert"}


def test_accept_unknown_duration_emits_indeterminate_activity_without_percent(iso_conv):
    """When source duration is unknown (None), progress emits indeterminate activity without percentage."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "nodur.mp4", duration=1.0)
    out = iso / "nodur_out.mkv"
    events = []

    cmd = [
        mc.find_ffmpeg(),
        "-hide_banner",
        "-nostdin",
        "-n",
        "-i",
        str(src),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        "-progress",
        "pipe:1",
        "-nostats",
        str(out),
    ]
    mc.run_ffmpeg_conversion(
        cmd,
        source_duration=None,
        progress_callback=lambda p: events.append(dict(p)),
    )
    assert out.exists()
    assert events, "Expected at least one progress event"
    assert all(e.get("indeterminate") is True and e.get("percent") is None for e in events)


# ===========================================================================
# 3. Section 9 publication, collision, disk space, cancel & crash recovery
# ===========================================================================


def test_publish_two_processes_same_destination_single_winner(iso_conv):
    """Section 9: Two real OS processes racing to publish the same destination with on_collision='fail'
    produce EXACTLY ONE winner; the other fails with DestinationExistsError."""
    _tmp, iso = iso_conv
    dest_dir = iso / "race_dest"
    dest_dir.mkdir()
    src = iso / "origin.mp4"
    src.write_bytes(b"origin")
    t1 = dest_dir / "temp_proc1.mkv"
    t2 = dest_dir / "temp_proc2.mkv"
    t1.write_bytes(b"PAYLOAD-PROC-1")
    t2.write_bytes(b"PAYLOAD-PROC-2")

    code = """
import json, sys, time
from pathlib import Path
from core.media_converter import DestinationExistsError, publish_artifact_atomically

temp_file, src, dest_dir, barrier_file = sys.argv[1:5]
# Spin briefly until barrier file exists so both processes race simultaneously
deadline = time.monotonic() + 5.0
while not Path(barrier_file).exists() and time.monotonic() < deadline:
    time.sleep(0.005)
try:
    p = publish_artifact_atomically(
        Path(temp_file),
        source_path=Path(src),
        dest_dir=Path(dest_dir),
        stem="same_target",
        ext=".mkv",
        on_collision="fail",
    )
    print(json.dumps({"winner": True, "path": str(p)}))
except DestinationExistsError:
    print(json.dumps({"winner": False}))
"""
    barrier = iso / "go.barrier"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path.cwd())
    p1 = subprocess.Popen(
        [sys.executable, "-c", code, str(t1), str(src), str(dest_dir), str(barrier)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", code, str(t2), str(src), str(dest_dir), str(barrier)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    time.sleep(0.1)
    barrier.write_text("go", encoding="utf-8")
    out1, err1 = p1.communicate(timeout=15)
    out2, err2 = p2.communicate(timeout=15)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2

    r1 = json.loads(out1.strip())
    r2 = json.loads(out2.strip())
    assert (r1["winner"] ^ r2["winner"]) is True, f"Expected single winner: r1={r1}, r2={r2}"
    final = dest_dir / "same_target.mkv"
    assert final.read_bytes() in (b"PAYLOAD-PROC-1", b"PAYLOAD-PROC-2")


def test_publish_third_party_file_created_during_conversion_preserved(iso_conv, monkeypatch):
    """Section 9: Third-party file created at intended path during conversion is NEVER overwritten."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "tp_src.mp4", duration=1.0)
    out_dir = iso / "tp_out"
    out_dir.mkdir()
    intended = out_dir / "tp_src.mkv"

    # Case 1: on_collision='rename' -> third-party file preserved, output published as 'tp_src (1).mkv'
    def _inject_third_party(_jid, _state):
        intended.write_bytes(b"THIRD-PARTY-IMPORTANT-DATA")

    monkeypatch.setattr(conv_mod, "_before_publish_hook", _inject_third_party)
    jid1 = conv_mod.enqueue_conversion(
        src,
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir), "on_collision": "rename"},
        auto_start=True,
    )
    j1 = jobs_mod.wait_job(jid1, timeout=30.0)
    assert j1.status == "done"
    assert intended.read_bytes() == b"THIRD-PARTY-IMPORTANT-DATA"
    assert Path(j1.results[0]["output_file"]).name == "tp_src (1).mkv"

    # Case 2: on_collision='fail' -> fails and preserves third-party file untouched
    intended2 = out_dir / "tp_fail.mkv"

    def _inject_tp2(_jid, _state):
        intended2.write_bytes(b"THIRD-PARTY-DO-NOT-TOUCH")

    monkeypatch.setattr(conv_mod, "_before_publish_hook", _inject_tp2)
    jid2 = conv_mod.enqueue_conversion(
        src,
        options={
            "profile": "remux",
            "target_container": "mkv",
            "output_dir": str(out_dir),
            "output_name": "tp_fail.mkv",
            "on_collision": "fail",
        },
        auto_start=True,
    )
    j2 = jobs_mod.wait_job(jid2, timeout=30.0)
    assert j2.status == "failed"
    assert intended2.read_bytes() == b"THIRD-PARTY-DO-NOT-TOUCH"


def test_publish_volume_without_atomic_publish_refused_before_enqueue_and_before_exec(iso_conv, monkeypatch):
    """Section 9: Volume without atomic non-overwriting publish is refused BEFORE enqueueing AND before executing."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "no_atomic.mp4", duration=1.0)
    out_dir = iso / "no_atomic_out"
    out_dir.mkdir()

    def _no_link(_s, _d):
        raise OSError(errno.EOPNOTSUPP, "Hard links not supported")

    def _no_renameat2(_s, _d):
        raise OSError(errno.ENOSYS, "renameat2 not supported")

    monkeypatch.setattr(os, "link", _no_link)
    monkeypatch.setattr(mc, "_linux_renameat2_noreplace", _no_renameat2)

    with pytest.raises(mc.AtomicPublishUnsupportedError):
        conv_mod.enqueue_conversion(
            src,
            options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
            auto_start=False,
        )

    # Also refused right before execution even if already queued
    jid = "prequeued-no-atomic"
    insert_job(
        jid,
        "local",
        str(src),
        status="queued",
        kind="convert",
        contract_version=2,
        options_json=json.dumps({"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)}),
    )
    jobs_mod.start_worker_loop()
    job = jobs_mod.wait_job(jid, timeout=20.0)
    assert job.status == "failed"
    assert "publicação atômica" in (job.error_message or "").lower()


def test_publish_same_source_and_destination_refused_direct_symlink_and_hardlink(iso_conv):
    """Section 9: Source == destination refused via direct path, symlink, and hard link; source intact."""
    _tmp, iso = iso_conv
    out_dir = iso / "same_dir"
    out_dir.mkdir()
    src = _make_synthetic_mp4(out_dir / "video.mp4", duration=1.0)
    src_hash = _sha256(src)

    # 1. Direct same path
    with pytest.raises(mc.SameSourceDestinationError):
        mc.check_source_ne_destination(src, out_dir / "video.mp4")

    # 2. Symlink pointing to source
    sym = out_dir / "alias_sym.mp4"
    sym.symlink_to(src)
    with pytest.raises(mc.SameSourceDestinationError):
        mc.check_source_ne_destination(src, sym)

    # 3. Hard link (another name for the exact same inode)
    hard = out_dir / "alias_hard.mp4"
    os.link(src, hard)
    with pytest.raises(mc.SameSourceDestinationError):
        mc.check_source_ne_destination(src, hard)

    # Also refused by enqueue_conversion when on_collision='fail'
    with pytest.raises(mc.SameSourceDestinationError):
        conv_mod.enqueue_conversion(
            src,
            options={
                "profile": "remux",
                "target_container": "mp4",
                "output_dir": str(out_dir),
                "output_name": "alias_hard.mp4",
                "on_collision": "fail",
            },
            auto_start=False,
        )
    assert _sha256(src) == src_hash


def test_publish_free_space_check_before_and_disk_full_during_ffmpeg(iso_conv, monkeypatch):
    """Section 9: Free space checked before start; disk-full during FFmpeg fails cleanly with no partial published."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "space_src.mp4", duration=1.0)
    out_dir = iso / "space_out"
    out_dir.mkdir()

    # 1. Pre-check low free space
    fake_usage = shutil._ntuple_diskusage(total=10_000_000, used=9_999_000, free=1000)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: fake_usage)

    jid1 = conv_mod.enqueue_conversion(
        src,
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
        auto_start=True,
    )
    j1 = jobs_mod.wait_job(jid1, timeout=20.0)
    assert j1.status == "failed"
    assert "espaço livre insuficiente" in (j1.error_message or "").lower()
    assert list(out_dir.glob("*.mkv")) == []

    # 2. Disk full during FFmpeg execution -> no partial published, temp dir cleaned
    monkeypatch.undo()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    monkeypatch.setattr("core.rag_bridge.schedule_background", lambda *a, **k: None)

    def _fake_disk_full(*_a, **_k):
        raise mc.InsufficientDiskSpaceError("Disco cheio durante a conversão: No space left on device")

    monkeypatch.setattr(conv_mod, "run_ffmpeg_conversion", _fake_disk_full)
    jid2 = conv_mod.enqueue_conversion(
        src,
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
        auto_start=True,
    )
    j2 = jobs_mod.wait_job(jid2, timeout=20.0)
    assert j2.status == "failed"
    assert "disco cheio" in (j2.error_message or "").lower()
    assert list(out_dir.glob("*.mkv")) == []
    assert list(out_dir.glob(f"{mc.TEMP_DIR_PREFIX}*")) == []


def test_publish_crash_recovery_before_after_third_party_and_tampered_temp_dir(iso_conv):
    """Section 9 'Limpeza e recuperação' table:
    1. Crash before publish -> temp dir with valid token removed, job failed.
    2. Crash after publish (final file matches saved identity) -> job done, temp dir removed, final kept.
    3. Crash with third-party file at final path -> third-party file untouched, job failed.
    4. Temp dir replaced by symlink or wrong token -> NEVER touched, warning logged."""
    _tmp, iso = iso_conv
    out_dir = iso / "rec_out"
    out_dir.mkdir()
    stale_hb = (datetime.now() - timedelta(seconds=600)).isoformat()

    # Case 1: Crash BEFORE publish (real temp dir + valid token, no final file)
    td1, tok1 = mc.create_exclusive_temp_dir(out_dir, "crash-before-1")
    (td1 / "output.mkv").write_bytes(b"partial")
    insert_job(
        "crash-before-1",
        "local",
        str(iso / "src1.mp4"),
        status="running",
        kind="convert",
        contract_version=2,
        options_json=json.dumps({"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)}),
    )
    update_job_fields(
        "crash-before-1",
        executor_pid=999999,
        executor_started_at="dead:0",
        heartbeat_at=stale_hb,
        result_json=json.dumps(
            {
                "conversion_state": {
                    "temp_dir": str(td1),
                    "temp_token": tok1,
                    "intended_output_path": str(out_dir / "src1.mkv"),
                    "artifact_identity": None,
                }
            }
        ),
    )

    rec1 = fail_orphan_running_jobs(stale_after_seconds=120)
    assert "crash-before-1" in rec1
    assert not td1.exists()
    assert jobs_mod.get_job("crash-before-1").status == "failed"

    # Case 2: Crash AFTER publish (final file has matching dev/ino identity)
    td2, tok2 = mc.create_exclusive_temp_dir(out_dir, "crash-after-2")
    tf2 = td2 / "output.mkv"
    tf2.write_bytes(b"COMPLETE-VALID-MEDIA")
    ident2 = mc.get_file_identity(tf2)
    final2 = out_dir / "src2.mkv"
    os.link(tf2, final2)

    insert_job(
        "crash-after-2",
        "local",
        str(iso / "src2.mp4"),
        status="running",
        kind="convert",
        contract_version=2,
        options_json=json.dumps({"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)}),
    )
    update_job_fields(
        "crash-after-2",
        executor_pid=999999,
        executor_started_at="dead:0",
        heartbeat_at=stale_hb,
        result_json=json.dumps(
            {
                "conversion_state": {
                    "temp_dir": str(td2),
                    "temp_token": tok2,
                    "intended_output_path": str(final2),
                    "artifact_identity": ident2,
                }
            }
        ),
    )

    rec2 = fail_orphan_running_jobs(stale_after_seconds=120)
    assert "crash-after-2" in rec2
    j2 = jobs_mod.get_job("crash-after-2")
    assert j2.status == "done" and j2.outcome == "converted"
    assert final2.exists() and final2.read_bytes() == b"COMPLETE-VALID-MEDIA"
    assert not td2.exists()

    # Case 3: Third-party file at final path (different identity) + temp dir replaced by symlink
    victim_dir = iso / "victim_dir"
    victim_dir.mkdir()
    (victim_dir / "precious.txt").write_text("KEEP ME", encoding="utf-8")
    sym_temp = out_dir / f"{mc.TEMP_DIR_PREFIX}sym_attack"
    sym_temp.symlink_to(victim_dir)

    tp_final = out_dir / "src3.mkv"
    tp_final.write_bytes(b"THIRD-PARTY-FILE")

    insert_job(
        "crash-tamper-3",
        "local",
        str(iso / "src3.mp4"),
        status="running",
        kind="convert",
        contract_version=2,
        options_json=json.dumps({"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)}),
    )
    update_job_fields(
        "crash-tamper-3",
        executor_pid=999999,
        executor_started_at="dead:0",
        heartbeat_at=stale_hb,
        result_json=json.dumps(
            {
                "conversion_state": {
                    "temp_dir": str(sym_temp),
                    "temp_token": "expected-token",
                    "intended_output_path": str(tp_final),
                    "artifact_identity": {"dev": 1, "ino": 1},
                }
            }
        ),
    )

    rec3 = fail_orphan_running_jobs(stale_after_seconds=120)
    assert "crash-tamper-3" in rec3
    j3 = jobs_mod.get_job("crash-tamper-3")
    assert j3.status == "failed"
    assert tp_final.read_bytes() == b"THIRD-PARTY-FILE"
    assert sym_temp.is_symlink()
    assert (victim_dir / "precious.txt").read_text(encoding="utf-8") == "KEEP ME"
    assert "link simbólico" in (j3.log_tail or "").lower()


def test_publish_cancel_kills_ffmpeg_within_12s_no_partial_no_orphans_and_batch_cancel(iso_conv):
    """Cancel a real running FFmpeg conversion within 12s: child_pid recorded, FFmpeg dead,
    no partial output published, temp dir cleaned, source untouched, and batch cancel stops next item."""
    _tmp, iso = iso_conv
    # 12s synthetic video transcoded to WebM (VP9 takes several seconds, giving plenty of window to cancel)
    src = _make_synthetic_mp4(iso / "long_cancel.mp4", duration=12.0, width=640, height=360)
    src_hash = _sha256(src)
    out_dir = iso / "cancel_out"

    batch = conv_mod.enqueue_conversion_batch(
        [src, src],
        options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True},
        auto_start=True,
    )
    j1_id, j2_id = batch["job_ids"]

    # Wait until j1 is running AND has recorded child_pid in DB
    deadline = time.monotonic() + 15.0
    child_pid = None
    while time.monotonic() < deadline:
        j1 = jobs_mod.get_job(j1_id)
        if j1 and j1.status == "running" and j1.child_pid:
            child_pid = int(j1.child_pid)
            break
        if j1 and j1.status in ("done", "failed", "cancelled"):
            break
        time.sleep(0.05)

    assert child_pid is not None, "Expected FFmpeg child_pid to be recorded in jobs table while running"

    t0 = time.monotonic()
    # Cancel the entire batch (cancels running j1 and queued j2)
    from app.queue import cancel_batch

    cancel_batch(batch["batch_id"])
    j1_end = jobs_mod.wait_job(j1_id, timeout=12.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 12.0, f"Cancel took too long: {elapsed:.2f}s"
    assert j1_end.status == "cancelled"
    assert jobs_mod.get_job(j2_id).status == "cancelled"

    # Confirm FFmpeg child process is dead
    alive = True
    try:
        os.kill(child_pid, 0)
    except ProcessLookupError:
        alive = False
    except PermissionError:
        alive = True
    assert alive is False, f"FFmpeg child PID {child_pid} still alive after cancel!"

    # Zero partial files published, temp dir cleaned, source untouched
    assert list(out_dir.glob("*.webm")) == []
    assert list(out_dir.glob(f"{mc.TEMP_DIR_PREFIX}*")) == []
    assert _sha256(src) == src_hash


# ===========================================================================
# 4. EV-914 Review Defect Tests (D1–D8 + Minor) — must FAIL on v1, PASS on v2
# ===========================================================================


def _make_rotated_mp4(path: Path, *, rotation: int, duration: float = 1.2) -> Path:
    """Create a 640x360 MP4 with real Display Matrix rotation metadata (90, 180, or 270)."""
    ffmpeg = mc.find_ffmpeg()
    raw = path.with_name(f".raw_{path.name}")
    r1 = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size=640x360:rate=24",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", str(raw),
        ],
        capture_output=True, text=True, check=False,
    )
    assert r1.returncode == 0, r1.stderr
    r2 = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-display_rotation:v:0", str(rotation),
            "-i", str(raw),
            "-c", "copy", str(path),
        ],
        capture_output=True, text=True, check=False,
    )
    raw.unlink(missing_ok=True)
    assert r2.returncode == 0, f"Failed to set display_rotation: {r2.stderr}"
    return path


def test_defect_d1_rotated_mobile_video_90_180_270_transcode_and_copy(iso_conv):
    """D1: 640x360 video with 90/180/270 deg rotation must succeed in transcode AND remux copy,
    preserving displayed orientation (360x640 for 90/270; 640x360 for 180)."""
    _tmp, iso = iso_conv
    out_dir = iso / "rot_out"

    for angle, expected_disp in [(90, (360, 640)), (180, (640, 360)), (270, (360, 640))]:
        # Create AVI/MP4 with rotation; force transcode by converting MP4->WebM and HEVC/MPEG4->MP4
        src = _make_rotated_mp4(iso / f"rot_{angle}.mp4", rotation=angle, duration=1.0)
        # 1. Remux copy to MKV
        j_copy = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src,
                options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
                auto_start=True,
            ),
            timeout=30.0,
        )
        assert j_copy.status == "done", f"Copy failed for rot={angle}: {j_copy.error_message}"

        # 2. Transcode (WebM) — FFmpeg auto-rotates pixels and strips rotation
        j_tr = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src,
                options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True},
                auto_start=True,
            ),
            timeout=60.0,
        )
        assert j_tr.status == "done", f"Transcode failed for rot={angle}: {j_tr.error_message}"
        out_p = Path(j_tr.results[0]["output_file"])
        pr = mc.probe_media(out_p)
        v0 = pr["video_streams"][0]
        assert (v0["width"], v0["height"]) == expected_disp


def test_defect_d2_shorter_audio_stream_extraction_mp3_m4a_copy_wav_and_truncated_fails(iso_conv):
    """D2: 6s video with 3s audio must succeed in mp3, m4a copy, and wav (2nd track) in MKV/MP4,
    while truly truncated audio must still fail validation."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    src_mkv = iso / "vid6_aud3.mkv"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=6:size=320x180:rate=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:duration=3",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "2:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        str(src_mkv),
    ]
    assert subprocess.run(cmd, capture_output=True).returncode == 0
    out_dir = iso / "d2_out"

    for profile, allow_re, a_idx in [("mp3", True, 0), ("m4a", False, 0), ("wav", True, 1)]:
        jid = conv_mod.enqueue_conversion(
            src_mkv,
            options={
                "profile": profile,
                "output_dir": str(out_dir),
                "allow_reencode": allow_re,
                "audio_stream_index": a_idx,
            },
            auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0)
        assert job.status == "done", f"D2 failed for {profile}: {job.error_message}"

    # Truly truncated audio (1s output vs 3s expected) MUST still fail validation
    trunc_wav = iso / "truncated.wav"
    assert subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(trunc_wav)],
        capture_output=True,
    ).returncode == 0
    src_probe = mc.probe_media(src_mkv)
    plan = mc.plan_conversion(src_probe, {"profile": "wav", "allow_reencode": True, "audio_stream_index": 0})
    with pytest.raises(mc.MediaConversionError, match="Duração"):
        mc.validate_converted_output(trunc_wav, src_probe, plan)


def test_defect_d3_sigkill_between_publish_and_db_write_with_and_without_collision_and_post_publish_db_error(
    iso_conv, monkeypatch
):
    """D3:
    (a,c) Real subprocess SIGKILL right after atomic publish (before post-publish DB write),
          BOTH without collision and with collision ('src (1).mkv'): recovery marks job DONE,
          exact path recorded, ONE single history row, third-party file intact.
    (b) DB error right after publish must NOT turn a published conversion into 'failed'."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "sigkill_src.mp4", duration=1.0)
    out_dir = iso / "d3_out"
    out_dir.mkdir()

    # Subprocess helper that runs execute_conversion_job and SIGKILLs itself
    # IMMEDIATELY after publish_artifact_atomically returns (BEFORE post-publish DB write!)
    kill_runner = """
import os, signal, sys
from pathlib import Path
import app.conversion as conv_mod
import app.jobs as jobs_mod
from config import Config
from database import claim_next_queued_job, get_process_identity, init_database

init_database()
exec_pid, exec_started = get_process_identity()
jid = claim_next_queued_job(
    worker_id="sigkill-w",
    supported_executors=jobs_mod.get_registered_executors(),
    executor_pid=exec_pid,
    executor_started_at=exec_started,
)
assert jid == sys.argv[1], f"claimed={jid}"

orig_pub = conv_mod.publish_artifact_atomically

def _pub_then_kill(*a, **kw):
    res = orig_pub(*a, **kw)
    os.kill(os.getpid(), signal.SIGKILL)
    return res

conv_mod.publish_artifact_atomically = _pub_then_kill
job = jobs_mod.get_job(jid)
conv_mod.execute_conversion_job(job)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path.cwd())
    env[DATA_DIR_ENV_VAR] = str(iso)

    # Case 1: SIGKILL with collision -> publishes 'sigkill_src (1).mkv' while 'sigkill_src.mkv' is third-party
    third_party = out_dir / "sigkill_src.mkv"
    third_party.write_bytes(b"THIRD-PARTY-UNTOUCHED")
    jid_col = conv_mod.enqueue_conversion(
        src,
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir), "on_collision": "rename"},
        auto_start=False,
    )
    p = subprocess.run([sys.executable, "-c", kill_runner, jid_col], env=env, capture_output=True)
    assert p.returncode == -9, f"Expected SIGKILL (-9), got {p.returncode}: {p.stderr.decode()}"

    # Recover dead executor
    rec = fail_orphan_running_jobs(stale_after_seconds=0)
    assert jid_col in rec
    j_rec = jobs_mod.get_job(jid_col)
    assert j_rec.status == "done", f"D3 collision SIGKILL became {j_rec.status}: {j_rec.error_message}"
    assert j_rec.outcome == "converted"
    expected_col = out_dir / "sigkill_src (1).mkv"
    assert expected_col.exists()
    assert third_party.read_bytes() == b"THIRD-PARTY-UNTOUCHED"
    assert list(out_dir.glob(f"{mc.TEMP_DIR_PREFIX}*")) == []
    h_rows = [h for h in list_history(operation="convert")["items"] if h["job_id"] == jid_col]
    assert len(h_rows) == 1 and h_rows[0]["status"] == "sucesso" and h_rows[0]["output_file"] == str(expected_col)

    # Case 2: SIGKILL without collision -> publishes 'no_col.mkv'
    jid_nocol = conv_mod.enqueue_conversion(
        src,
        options={
            "profile": "remux",
            "target_container": "mkv",
            "output_dir": str(out_dir),
            "output_name": "no_col",
            "on_collision": "rename",
        },
        auto_start=False,
    )
    p2 = subprocess.run([sys.executable, "-c", kill_runner, jid_nocol], env=env, capture_output=True)
    assert p2.returncode == -9
    rec2 = fail_orphan_running_jobs(stale_after_seconds=0)
    assert jid_nocol in rec2
    j_rec2 = jobs_mod.get_job(jid_nocol)
    assert j_rec2.status == "done" and j_rec2.outcome == "converted"
    assert (out_dir / "no_col.mkv").exists()
    h_rows2 = [h for h in list_history(operation="convert")["items"] if h["job_id"] == jid_nocol]
    assert len(h_rows2) == 1 and h_rows2[0]["output_file"] == str(out_dir / "no_col.mkv")

    # Case 3 (D3b): DB error right AFTER publish must NOT flip job to 'failed' or lose output_file
    calls = {"n": 0}
    orig_update = conv_mod.update_job_result_json_owned

    def _fail_post_publish_db(jid, payload, **kw):
        calls["n"] += 1
        if isinstance(payload, dict) and payload.get("output_file"):
            raise sqlite3.OperationalError("database is locked")
        return orig_update(jid, payload, **kw)

    monkeypatch.setattr(conv_mod, "update_job_result_json_owned", _fail_post_publish_db)
    jid_db = conv_mod.enqueue_conversion(
        src,
        options={
            "profile": "remux",
            "target_container": "mkv",
            "output_dir": str(out_dir),
            "output_name": "post_pub_db_err",
            "on_collision": "rename",
        },
        auto_start=True,
    )
    j_db = jobs_mod.wait_job(jid_db, timeout=30.0)
    assert j_db.status == "done", f"D3b post-publish DB error turned success into {j_db.status}: {j_db.error_message}"
    assert Path(j_db.results[0]["output_file"]).name == "post_pub_db_err.mkv"


def test_defect_d4_output_name_with_dots_preserved_in_prediction_and_execution(iso_conv):
    """D4: Dots in output_name ('Aula 1.5 introducao', 'Dr. Silva', 'v2.0') must NOT be truncated."""
    _tmp, iso = iso_conv
    src = _make_synthetic_mp4(iso / "dots_src.mp4", duration=1.0)
    out_dir = iso / "d4_out"

    for raw_name, expected_name in [
        ("Aula 1.5 introducao", "Aula 1.5 introducao.mp3"),
        ("Dr. Silva", "Dr. Silva.mp3"),
        ("v2.0", "v2.0.mp3"),
        ("v2.0.mp3", "v2.0.mp3"),
    ]:
        pred = conv_mod.predict_output_path(src, output_dir=out_dir, profile="mp3", output_name=raw_name)
        assert pred.name == expected_name, f"Predicted {pred.name!r}, expected {expected_name!r}"

    jid = conv_mod.enqueue_conversion(
        src,
        options={
            "profile": "mp3",
            "output_dir": str(out_dir),
            "output_name": "Aula 1.5 introducao",
            "allow_reencode": True,
        },
        auto_start=True,
    )
    job = jobs_mod.wait_job(jid, timeout=30.0)
    assert job.status == "done"
    assert Path(job.results[0]["output_file"]).name == "Aula 1.5 introducao.mp3"


def test_defect_d5_same_folder_same_format_rename_and_fail(iso_conv):
    """D5: base.mp4 -> mp4 in same folder:
    - with on_collision='rename': predicts and publishes 'base (1).mp4', source intact;
    - with on_collision='fail': refused BEFORE enqueueing."""
    _tmp, iso = iso_conv
    same_dir = iso / "d5_same"
    same_dir.mkdir()
    src = _make_synthetic_mp4(same_dir / "base.mp4", duration=1.0)
    src_hash = _sha256(src)

    # With on_collision='fail' -> refused BEFORE enqueueing
    with pytest.raises(mc.SameSourceDestinationError):
        conv_mod.enqueue_conversion(
            src,
            options={"profile": "mp4", "output_dir": str(same_dir), "on_collision": "fail"},
            auto_start=False,
        )

    # With on_collision='rename' -> predicts 'base (1).mp4' and succeeds without touching source
    pred = conv_mod.predict_output_path(src, output_dir=same_dir, profile="mp4", on_collision="rename")
    assert pred.name == "base (1).mp4"

    jid = conv_mod.enqueue_conversion(
        src,
        options={"profile": "mp4", "output_dir": str(same_dir), "on_collision": "rename"},
        auto_start=True,
    )
    job = jobs_mod.wait_job(jid, timeout=30.0)
    assert job.status == "done", f"D5 rename failed: {job.error_message}"
    out_p = Path(job.results[0]["output_file"])
    assert out_p.name == "base (1).mp4"
    assert _sha256(src) == src_hash


def test_defect_d6_remux_preserves_subtitles_and_confirm_discard_streams_enforced(iso_conv):
    """D6:
    - MKV -> MKV remux preserves subtitle streams.
    - MKV with subrip subtitle -> WebM (incompatible subtitle) refuses without confirm_discard_streams=True
      and succeeds with confirm_discard_streams=True.
    - suggest_operation reports discarded_streams and requires_discard_confirmation."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    srt = iso / "sub.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nOla mundo\n", encoding="utf-8")
    src_mkv = iso / "with_sub.mkv"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1.2:size=320x180:rate=24",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1.2",
        "-i",
        str(srt),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "2:s:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-c:s",
        "srt",
        str(src_mkv),
    ]
    assert subprocess.run(cmd, capture_output=True).returncode == 0
    out_dir = iso / "d6_out"

    # 1. MKV -> MKV remux MUST preserve the subtitle stream!
    j_mkv = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_mkv,
            options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_mkv.status == "done", j_mkv.error_message
    out_mkv_probe = mc.probe_media(Path(j_mkv.results[0]["output_file"]))
    assert out_mkv_probe["has_subtitles"], "D6: MKV->MKV remux discarded subtitle stream!"

    # 2. MKV (with srt) -> WebM: suggest_operation informs discarded subtitle & requires_discard_confirmation
    sug = conv_mod.suggest_operation(src_mkv, target_profile="webm")
    assert sug["requires_discard_confirmation"] is True
    assert any(d["type"] == "subtitle" for d in sug["discarded_streams"])

    # Without confirm_discard_streams -> refused
    j_ref = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_mkv,
            options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True, "confirm_discard_streams": False},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_ref.status == "failed"
    assert "confirm_discard_streams" in (j_ref.error_message or "")

    # With confirm_discard_streams=True -> succeeds
    j_ok = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_mkv,
            options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True, "confirm_discard_streams": True},
            auto_start=True,
        ),
        timeout=60.0,
    )
    assert j_ok.status == "done", j_ok.error_message


def test_defect_d7_fps_validation_and_stream_by_stream_codec_validation(iso_conv):
    """D7:
    - 6 fps output must be REJECTED for 24 fps CFR source; VFR source must not false-fail.
    - Stream-by-stream codec validation must reject mismatched 2nd stream codec (not set intersection)."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    src_24 = _make_synthetic_mp4(iso / "src24.mp4", duration=1.5)
    out_6 = iso / "out6.mp4"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.5:size=320x180:rate=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", str(out_6),
        ],
        capture_output=True,
    ).returncode == 0

    src_probe = mc.probe_media(src_24)
    plan = mc.plan_conversion(src_probe, {"profile": "mp4", "allow_reencode": True})
    with pytest.raises(mc.MediaConversionError, match="FPS|quadros"):
        mc.validate_converted_output(out_6, src_probe, plan)

    # A real VFR source should NOT raise FPS mismatch, copied or re-encoded (EV-928: it used to be simulated by
    # marking the 24 fps file as VFR, with an output that had lost 27 of 36 frames)
    vfr, same, encoded = iso / "vfr.mp4", iso / "vfr_copy.mp4", iso / "vfr_encoded.mp4"
    x264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac"]
    base = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i"]
    subprocess.run([*base, str(src_24), "-vf", "select='lt(t,0.5)+not(mod(n,4))'", "-fps_mode", "vfr", *x264, str(vfr)], check=True)
    vfr_probe = mc.probe_media(vfr)
    assert vfr_probe["video_streams"][0]["is_vfr"] is True
    vfr_plan = mc.plan_conversion(vfr_probe, {"profile": "mp4", "allow_reencode": True})
    for args, out in ((["-c", "copy"], same), (x264, encoded)):
        subprocess.run([*base, str(vfr), *args, str(out)], check=True)
        mc.validate_converted_output(out, vfr_probe, vfr_plan)

    # Stream-by-stream codec mismatch (e.g. 2 audio streams: [aac, mp3] expected [aac, aac])
    fake_out_probe = mc.probe_media(src_24)
    fake_out_probe["audio_streams"] = [
        {"index": 1, "codec_name": "aac", "duration": 1.5},
        {"index": 2, "codec_name": "mp3", "duration": 1.5},
    ]
    two_a_plan = dict(plan)
    two_a_plan["selected_audio"] = [
        {"index": 1, "codec_name": "aac"},
        {"index": 2, "codec_name": "aac"},
    ]
    two_a_plan["expected_audio_codecs"] = ("aac",)
    two_a_plan["expected_audio_codecs_per_stream"] = [{"aac"}, {"aac"}]
    orig_probe = mc.probe_media
    try:
        mc.probe_media = lambda _p, **kw: fake_out_probe
        with pytest.raises(mc.MediaConversionError, match="faixa|Codec"):
            mc.validate_converted_output(src_24, src_probe, two_a_plan)
    finally:
        mc.probe_media = orig_probe


def test_defect_d8_ac3_51_side_to_webm_and_odd_dimensions_321x181_to_mp4(iso_conv):
    """D8:
    - AC3 5.1(side) -> WebM (Opus) succeeds keeping 6 channels.
    - AVI 321x181 -> MP4 is refused BEFORE running FFmpeg with clear explanation & working alternative."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    out_dir = iso / "d8_out"

    # 1. AC3 5.1(side) -> WebM (Opus, 6 channels)
    src_51 = iso / "ac3_51_side.mkv"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.0:size=320x180:rate=24",
            "-f", "lavfi", "-i", "anoisesrc=duration=1.0",
            "-filter_complex", "[1:a]pan=5.1(side)|FL=c0|FR=c0|FC=c0|LFE=c0|SL=c0|SR=c0[a]",
            "-map", "0:v:0", "-map", "[a]",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", str(src_51),
        ],
        capture_output=True,
    ).returncode == 0

    j_51 = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_51,
            options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True},
            auto_start=True,
        ),
        timeout=60.0,
    )
    assert j_51.status == "done", f"D8 AC3 5.1(side)->WebM failed: {j_51.error_message}"
    p51 = mc.probe_media(Path(j_51.results[0]["output_file"]))
    assert p51["audio_streams"][0]["codec_name"] == "opus"
    assert p51["audio_streams"][0]["channels"] == 6

    # 2. AVI 321x181 -> MP4 refused BEFORE running FFmpeg with clear explanation & alternative
    odd_avi = _make_synthetic_avi(iso / "odd_321x181.avi", duration=1.0, width=321, height=181)
    j_odd = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            odd_avi,
            options={"profile": "mp4", "output_dir": str(out_dir), "allow_reencode": True},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_odd.status == "failed"
    msg = (j_odd.error_message or "").lower()
    assert "ímpar" in msg or "impares" in msg or "ímpares" in msg, f"Expected clear odd-dim error, got: {j_odd.error_message}"
    assert "mkv" in msg or "webm" in msg, f"Expected alternative format suggestion, got: {j_odd.error_message}"


def test_defect_minor_relative_dash_filename_stored_absolute_and_recovery_log_no_none(iso_conv, monkeypatch):
    """Minor fixes:
    - Relative filename starting with '-' ('-x.mp4') is stored as absolute path and works with ffprobe/ffmpeg.
    - Successful crash recovery does NOT log '[recovery] None'."""
    _tmp, iso = iso_conv
    work_sub = iso / "rel_dir"
    work_sub.mkdir()
    dash_file = _make_synthetic_mp4(work_sub / "-x.mp4", duration=1.0)
    out_dir = iso / "minor_out"

    monkeypatch.chdir(work_sub)
    jid = conv_mod.enqueue_conversion(
        "-x.mp4",
        options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
        auto_start=True,
    )
    j_stored = jobs_mod.get_job(jid)
    assert Path(j_stored.input_value).is_absolute(), f"Stored relative path: {j_stored.input_value!r}"
    j_done = jobs_mod.wait_job(jid, timeout=30.0)
    assert j_done.status == "done", f"'-x.mp4' failed: {j_done.error_message}"

    # Verify recovery log does NOT contain '[recovery] None'
    td, tok = mc.create_exclusive_temp_dir(out_dir, "minor-rec")
    tf = td / "output.mkv"
    tf.write_bytes(b"OK-DATA")
    ident = mc.get_file_identity(tf)
    final_p = out_dir / "minor_rec_ok.mkv"
    os.link(tf, final_p)
    stale_hb = (datetime.now() - timedelta(seconds=600)).isoformat()
    insert_job("minor-rec", "local", str(dash_file), status="running", kind="convert", contract_version=2)
    update_job_fields(
        "minor-rec",
        executor_pid=999999,
        executor_started_at="dead:0",
        heartbeat_at=stale_hb,
        result_json=json.dumps(
            {"conversion_state": {"temp_dir": str(td), "temp_token": tok, "intended_output_path": str(final_p), "artifact_identity": ident}}
        ),
    )
    fail_orphan_running_jobs(stale_after_seconds=120)
    j_rec = jobs_mod.get_job("minor-rec")
    assert j_rec.status == "done"
    assert "[recovery] None" not in (j_rec.log_tail or "")


# ===========================================================================
# 5. EV-917 Review Defect Tests (R1–R5 + Minor) — must FAIL on v2, PASS on v3
# ===========================================================================


def _make_cover_jpg(path: Path) -> Path:
    ffmpeg = mc.find_ffmpeg()
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:d=0.1", "-frames:v", "1", str(path)],
        capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stderr
    return path


def test_defect_r3_r1_cover_art_in_mkv_hevc_to_mp4_and_mkv_font_attachment(iso_conv):
    """R1:
    - MP4 with cover art -> MKV (copy and transcode) preserves cover art as attached_pic=1 (not 2nd video).
    - MP4 HEVC with cover art -> MP4 (H.264) transcodes ONLY main video and preserves cover art.
    - MKV with font/binary attachment -> MKV preserves attachment."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    cov = _make_cover_jpg(iso / "cover.jpg")
    out_dir = iso / "r1_out"

    # 1. MP4 (HEVC + AAC + cover)
    mp4_hevc_cov = iso / "hevc_cov.mp4"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.0:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
            "-i", str(cov),
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:v:0",
            "-c:v:0", "libx265", "-pix_fmt:v:0", "yuv420p", "-c:a", "aac",
            "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
            str(mp4_hevc_cov),
        ],
        capture_output=True,
    ).returncode == 0

    # 1a. MP4 with cover -> MKV remux copy
    j_mkv_copy = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            mp4_hevc_cov,
            options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_mkv_copy.status == "done", f"R1 MP4+cover->MKV copy failed: {j_mkv_copy.error_message}"
    p_mkv = mc.probe_media(Path(j_mkv_copy.results[0]["output_file"]))
    assert len(p_mkv["video_streams"]) == 1
    assert any(a["type"] == "attached_pic" for a in p_mkv["attachment_streams"])

    # 1b. MP4 HEVC with cover -> MP4 H.264 transcode
    j_mp4_tr = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            mp4_hevc_cov,
            options={"profile": "mp4", "output_dir": str(out_dir), "allow_reencode": True},
            auto_start=True,
        ),
        timeout=45.0,
    )
    assert j_mp4_tr.status == "done", f"R1 HEVC+cover->MP4 failed: {j_mp4_tr.error_message}"
    p_mp4 = mc.probe_media(Path(j_mp4_tr.results[0]["output_file"]))
    assert len(p_mp4["video_streams"]) == 1 and p_mp4["video_streams"][0]["codec_name"] == "h264"
    assert any(a["type"] == "attached_pic" for a in p_mp4["attachment_streams"])

    # 2. MKV with font attachment -> MKV remux preserves attachment
    font = iso / "dummy.ttf"
    font.write_bytes(b"FAKE-TTF-FONT-DATA")
    mkv_att = iso / "with_font.mkv"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.0:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
            "-attach", str(font), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
            str(mkv_att),
        ],
        capture_output=True,
    ).returncode == 0
    j_att = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            mkv_att,
            options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_att.status == "done", f"R1 MKV+font->MKV failed: {j_att.error_message}"
    p_att = mc.probe_media(Path(j_att.results[0]["output_file"]))
    assert any(a["type"] == "attachment" for a in p_att["attachment_streams"])


def test_defect_r3_r2_mp4_mov_text_subtitle_to_mkv_converts_to_srt_and_informs(iso_conv):
    """R2: MP4 with mov_text subtitle -> MKV (copy & mkv profile) succeeds by converting
    subtitle to SRT, without re-encoding audio/video, and reports style loss in suggest, log, and history."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    srt = iso / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nLegenda MP4\n", encoding="utf-8")
    mp4_sub = iso / "with_mov_text.mp4"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.2:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2",
            "-i", str(srt),
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "mov_text",
            str(mp4_sub),
        ],
        capture_output=True,
    ).returncode == 0
    out_dir = iso / "r2_out"

    sug = conv_mod.suggest_operation(mp4_sub, target_profile="remux", target_container="mkv")
    assert sug["compatible"] is True and sug["uses_copy"] is True
    assert sug.get("subtitle_conversions"), f"R2: suggest_operation did not report subtitle conversion: {sug}"
    assert "estilo" in sug["subtitle_conversions"][0]["note"].lower()

    j = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            mp4_sub,
            options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir)},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j.status == "done", f"R2 MP4 mov_text->MKV failed: {j.error_message}"
    p = mc.probe_media(Path(j.results[0]["output_file"]))
    assert p["has_subtitles"] and p["subtitle_streams"][0]["codec_name"] in ("subrip", "srt")
    assert "estilo" in (j.log_tail or "").lower()
    h = [x for x in list_history(operation="convert")["items"] if x["job_id"] == j.id][0]
    assert h["details"].get("subtitle_conversions")


def test_defect_r3_r3_duration_uses_only_output_streams_when_longer_stream_discarded(iso_conv):
    """R3: 2s video + 2s audio + 5s subtitle (discarded with confirmation) -> MP4/WebM must succeed
    using the 2s duration of output streams, NOT the 5s container duration."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    srt = iso / "long5s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:05,000\nLegenda longa de 5 segundos\n", encoding="utf-8")
    src_mkv = iso / "vid2_sub5.mkv"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2.0:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
            "-i", str(srt),
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt",
            str(src_mkv),
        ],
        capture_output=True,
    ).returncode == 0
    out_dir = iso / "r3_out"

    j = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_mkv,
            options={
                "profile": "mp4",
                "output_dir": str(out_dir),
                "confirm_discard_streams": True,
            },
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j.status == "done", f"R3 2s video + 5s discarded subtitle -> MP4 failed: {j.error_message}"


def test_defect_r3_r4_opus_remaps_all_nonstandard_layouts_and_refuses_gt8_channels(iso_conv):
    """R4/S2: 5.0(side), quad(side), 4.0, and 2.1 -> WebM (Opus) must all succeed with Opus-safe
    aformat channel layouts; >8 channels must be refused before FFmpeg."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    out_dir = iso / "r4_out"

    for layout, expected_ch, expected_layout in [
        ("5.0(side)", 6, "5.1"),
        ("quad(side)", 4, "quad"),
        ("4.0", 6, "5.1"),
        ("2.1", 6, "5.1"),
    ]:
        safe = layout.replace("(", "_").replace(")", "_")
        src = iso / f"aud_{safe}.mkv"
        assert subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=0.8:size=320x180:rate=24",
                "-f", "lavfi", "-i", "anoisesrc=duration=0.8",
                "-af", f"aformat=channel_layouts={layout}",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac",
                str(src),
            ],
            capture_output=True,
        ).returncode == 0

        j = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src,
                options={"profile": "webm", "output_dir": str(out_dir), "allow_reencode": True},
                auto_start=True,
            ),
            timeout=60.0,
        )
        assert j.status == "done", f"R4/S2 layout {layout} -> WebM failed: {j.error_message}"
        p = mc.probe_media(Path(j.results[0]["output_file"]))
        assert p["audio_streams"][0]["codec_name"] == "opus"
        assert p["audio_streams"][0]["channels"] == expected_ch
        assert p["audio_streams"][0]["channel_layout"] == expected_layout

    # >8 channels refused before FFmpeg
    fake_probe = {
        "path": str(iso / "fake10ch.mkv"),
        "duration": 1.0,
        "size_bytes": 1000,
        "video_streams": [{"index": 0, "codec_name": "h264", "width": 320, "height": 180, "display_width": 320, "display_height": 180}],
        "audio_streams": [{"index": 1, "codec_name": "flac", "channels": 10, "channel_layout": "10.0"}],
        "subtitle_streams": [],
        "attachment_streams": [],
        "other_streams": [],
    }
    with pytest.raises(mc.ConversionCompatibilityError, match="8 canais|Opus"):
        mc.plan_conversion(fake_probe, {"profile": "webm", "allow_reencode": True})


def test_defect_r3_r5_data_stream_tmcd_reported_in_discarded_without_requiring_confirmation(iso_conv):
    """R5: MP4 with timecode (tmcd) data stream reports it in discarded_streams (suggest, log, history)
    WITHOUT requiring confirm_discard_streams=True."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    src_tmcd = iso / "with_tmcd.mp4"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.0:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
            "-timecode", "00:00:00:00",
            str(src_tmcd),
        ],
        capture_output=True,
    ).returncode == 0
    out_dir = iso / "r5_out"

    sug = conv_mod.suggest_operation(src_tmcd, target_profile="remux", target_container="mkv")
    assert any(d["type"] == "data" for d in sug["discarded_streams"]), f"R5: tmcd missing from discarded_streams: {sug}"
    assert sug["requires_discard_confirmation"] is False

    # Must succeed WITHOUT confirm_discard_streams=True
    j = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_tmcd,
            options={"profile": "remux", "target_container": "mkv", "output_dir": str(out_dir), "confirm_discard_streams": False},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j.status == "done", f"R5 tmcd failed: {j.error_message}"
    h = [x for x in list_history(operation="convert")["items"] if x["job_id"] == j.id][0]
    assert any(d["type"] == "data" for d in h["details"].get("discarded_streams", []))


def test_defect_r3_minor_error_summary_prefers_real_error_line_over_qavg():
    """Minor: _summarize_ffmpeg_error must prefer actual error line over noisy stats like 'Qavg: 99.858'."""
    lines = [
        "[libx264 @ 0x1234] width not divisible by 2 (321x181)",
        "Error initializing output stream 0:0 -- Error while opening encoder for output stream #0:0",
        "[aac @ 0x5678] Qavg: 99.858",
        "Conversion failed!",
    ]
    summary = mc._summarize_ffmpeg_error(lines, 234)
    assert "Qavg" not in summary, f"Picked useless Qavg line: {summary!r}"
    assert "error" in summary.lower() or "divisible" in summary.lower()


def _stream_facts(path: Path) -> list[tuple[str, str, str]]:
    """(type, codec, MD5 of the decoded content) of every audio/video stream, read without any app code."""
    probe = subprocess.run(
        [mc.find_ffprobe(), "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    streams = [st for st in json.loads(probe.stdout or "{}").get("streams", []) if st["codec_type"] in ("video", "audio")]
    hashes = subprocess.run(
        [mc.find_ffmpeg(), "-v", "error", "-i", str(path), "-map", "0:v?", "-map", "0:a?", "-f", "streamhash",
         "-hash", "md5", "-"],
        capture_output=True, text=True,
    ).stdout.split()
    streams.sort(key=lambda st: st["codec_type"] != "video")
    digests = [h.split("=")[-1] for h in hashes] + ["undecodable"] * len(streams)
    return [(st["codec_type"], st.get("codec_name") or "?", dg) for st, dg in zip(streams, digests)]


def _ffmpeg_can_copy(src: Path, container: str, tmp_dir: Path, *, audio_only: bool = False) -> tuple[bool, str]:
    """Independent oracle (EV-925): does a plain 'ffmpeg -c copy' keep every codec and all decoded content?"""
    out = tmp_dir / f"oracle_{src.stem}.{container}"
    maps = ["-map", "0:a"] if audio_only else ["-map", "0:v", "-map", "0:a?"]
    r = subprocess.run(
        [mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", "-i", str(src), *maps, "-c", "copy", str(out)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return False, r.stderr.strip()[-200:]
    want = [f for f in _stream_facts(src) if not audio_only or f[0] == "audio"]
    got = _stream_facts(out)
    out.unlink()
    return got == want, f"{want} -> {got}"


MATRIX_SOURCES = [
    ("mp4_h264", ["none", "cover", "subtitle", "two_audio", "data", "delayed_audio", "delayed_video", "long_subtitle", "long_second_audio"]),
    ("mp4_hevc", ["none", "cover", "subtitle", "two_audio", "data", "delayed_audio", "delayed_video", "long_subtitle", "long_second_audio"]),
    ("mkv", ["none", "cover", "subtitle", "two_audio", "attachment", "delayed_audio", "delayed_video", "long_subtitle", "long_second_audio"]),
    ("avi", ["none", "two_audio"]),
    ("mov", ["none", "subtitle", "two_audio", "data", "delayed_audio", "delayed_video", "long_subtitle", "long_second_audio"]),
    ("ts", ["none", "two_audio", "delayed_audio", "delayed_video", "long_second_audio"]),
]
assert sum(len(extras) for _kind, extras in MATRIX_SOURCES) * 7 == 294


@pytest.mark.parametrize("src_kind, extras", MATRIX_SOURCES, ids=[k for k, _ in MATRIX_SOURCES])
def test_matrix_real_ffmpeg_sources_extras_destinations(iso_conv, src_kind, extras):
    """Mandatory EV-917 + EV-922 (S4) matrix with real FFmpeg & FFprobe:
    - Sources: mp4 H.264, mp4 HEVC, mkv, avi, mov, ts
    - Extras (where supported): none, cover, subtitle, two_audio, attachment, data (tmcd),
      delayed_audio, delayed_video, long_subtitle, long_second_audio
    - Destinations: mp4, mkv, webm, mp3, remux->mkv, remux->mp4, remux->mov (294 cells, one test per source)
    Every combination must EITHER succeed with FFprobe stream counts matching suggest_operation,
    OR be refused with explanation BEFORE starting FFmpeg. Any FFmpeg/validation failure fails the test."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    src_dir = iso / "matrix_src"
    out_dir = iso / "matrix_out"
    src_dir.mkdir()
    out_dir.mkdir()

    cov = _make_cover_jpg(src_dir / "cov.jpg")
    srt = src_dir / "sub.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:00,500\nMatrix\n", encoding="utf-8")
    srt_long = src_dir / "sub_long.srt"
    srt_long.write_text("1\n00:00:00,000 --> 00:00:02,000\nMatrix long subtitle\n", encoding="utf-8")
    font = src_dir / "font.ttf"
    font.write_bytes(b"FAKE-TTF-MATRIX")

    def _run(args):
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args], capture_output=True, text=True)
        assert r.returncode == 0, f"Setup FFmpeg failed: {r.stderr}"

    def _gen_source(kind: str, extra: str) -> Path:
        ext_map = {"mkv": "mkv", "avi": "avi", "mov": "mov", "ts": "ts"}
        ext = ext_map.get(kind, "mp4")
        p = src_dir / f"{kind}_{extra}.{ext}"
        v_in = ["-f", "lavfi", "-i", "testsrc=duration=0.6:size=64x64:rate=8"]
        a_in = ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.6"]
        if kind in ("mp4_h264", "mkv", "mov", "ts"):
            v_enc, a_enc = ["-c:v:0", "libx264", "-pix_fmt:v:0", "yuv420p", "-preset", "ultrafast"], ["-c:a", "aac"]
        elif kind == "mp4_hevc":
            v_enc, a_enc = ["-c:v:0", "libx265", "-pix_fmt:v:0", "yuv420p", "-preset", "ultrafast"], ["-c:a", "aac"]
        else:  # avi
            v_enc, a_enc = ["-c:v:0", "mpeg4"], ["-c:a", "pcm_s16le"]

        if extra == "none":
            _run([*v_in, *a_in, "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc, str(p)])
        elif extra == "cover":
            if kind == "mkv":
                _run([
                    *v_in, *a_in, "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc,
                    "-attach", str(cov), "-metadata:s:t:0", "mimetype=image/jpeg", "-metadata:s:t:0", "filename=cover.jpg",
                    str(p),
                ])
            else:
                _run([
                    *v_in, *a_in, "-i", str(cov),
                    "-map", "0:v:0", "-map", "1:a:0", "-map", "2:v:0",
                    *v_enc, *a_enc, "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
                    str(p),
                ])
        elif extra == "subtitle":
            s_codec = "srt" if kind == "mkv" else "mov_text"
            _run([*v_in, *a_in, "-i", str(srt), "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0", *v_enc, *a_enc, "-c:s", s_codec, str(p)])
        elif extra == "long_subtitle":
            s_codec = "srt" if kind == "mkv" else "mov_text"
            _run([*v_in, *a_in, "-i", str(srt_long), "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0", *v_enc, *a_enc, "-c:s", s_codec, str(p)])
        elif extra == "two_audio":
            _run([
                *v_in, *a_in, "-f", "lavfi", "-i", "sine=frequency=880:duration=0.6",
                "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", *v_enc, *a_enc, str(p),
            ])
        elif extra == "long_second_audio":
            _run([
                *v_in, *a_in, "-f", "lavfi", "-i", "sine=frequency=880:duration=2.0",
                "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", *v_enc, *a_enc, str(p),
            ])
        elif extra == "delayed_audio":
            _run([
                "-f", "lavfi", "-i", "testsrc=duration=1.0:size=64x64:rate=8",
                "-itsoffset", "0.7", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
                "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc, str(p),
            ])
        elif extra == "delayed_video":
            _run([
                "-itsoffset", "0.7", "-f", "lavfi", "-i", "testsrc=duration=1.0:size=64x64:rate=8",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
                "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc, str(p),
            ])
        elif extra == "attachment":
            _run([
                *v_in, *a_in, "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc,
                "-attach", str(font), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
                str(p),
            ])
        elif extra == "data":
            _run([*v_in, *a_in, "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc, "-timecode", "00:00:00:00", str(p)])
        return p

    dest_specs = [
        ("mp4", {"profile": "mp4", "allow_reencode": True, "confirm_discard_streams": True}),
        ("mkv", {"profile": "mkv", "allow_reencode": True, "confirm_discard_streams": True}),
        ("webm", {"profile": "webm", "allow_reencode": True, "confirm_discard_streams": True}),
        ("mp3", {"profile": "mp3", "allow_reencode": True}),
        ("remux_mkv", {"profile": "remux", "target_container": "mkv", "confirm_discard_streams": True}),
        ("remux_mp4", {"profile": "remux", "target_container": "mp4", "confirm_discard_streams": True}),
        ("remux_mov", {"profile": "remux", "target_container": "mov", "confirm_discard_streams": True}),
    ]

    tested = 0
    for extra in extras:
        src_path = _gen_source(src_kind, extra)
        src_probe = mc.probe_media(src_path)
        for dest_label, opts_base in dest_specs:
            tested += 1
            sug = conv_mod.suggest_operation(
                src_path,
                target_profile=opts_base["profile"],
                target_container=opts_base.get("target_container"),
            )
            cell = f"{src_kind}/{extra}->{dest_label}"
            if not sug["compatible"]:
                # EV-925 (REV-04): FFmpeg itself, never the app's own table, decides whether a refusal is right.
                assert sug["reason"], f"{cell}: refused without explanation"
                assert opts_base["profile"] == "remux", f"{cell}: refused although re-encoding is allowed"
                raw_ok, raw_detail = _ffmpeg_can_copy(src_path, opts_base["target_container"], out_dir)
                assert not raw_ok, f"{cell}: refused ({sug['reason']}) but FFmpeg copies it ({raw_detail})"
                continue

            opts = {
                **opts_base,
                "output_dir": str(out_dir),
                "output_name": f"{src_kind}_{extra}_{dest_label}",
                "on_collision": "rename",
            }
            jid = conv_mod.enqueue_conversion(src_path, options=opts, auto_start=True)
            job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
            assert job.status == "done", f"MATRIX FAIL {cell}: {job.error_message}"

            out_p = Path(job.results[0]["output_file"])
            out_probe = mc.probe_media(out_p)
            exp = sug["expected_streams"]
            assert len(out_probe["video_streams"]) == exp["video"], f"{cell} video count"
            assert len(out_probe["audio_streams"]) == exp["audio"], f"{cell} audio count"
            assert len(out_probe["subtitle_streams"]) == exp["subtitle"], f"{cell} subtitle count"
            out_att = [a for a in out_probe["attachment_streams"] if a["type"] == "attachment"]
            out_cov = [a for a in out_probe["attachment_streams"] if a["type"] == "attached_pic"]
            assert len(out_att) == exp["attachment"], f"{cell} attachment count"
            assert len(out_cov) == exp["cover_art"], f"{cell} cover_art count"

    assert tested == len(extras) * 7


# ===========================================================================
# 6. EV-922 Review Defect Tests (S1–S4 + Minor) — must FAIL on v3, PASS on v4
# ===========================================================================


def test_defect_r4_s1_delayed_audio_and_video_and_long_kept_subtitle_and_truncated_stream(iso_conv):
    """S1:
    - Delayed audio (0.6s and 2.0s) in MP4/MOV/TS -> mp4, webm, mkv, remux must SUCCEED.
    - Delayed video (0.6s) -> mp4, mkv, webm must SUCCEED.
    - Kept long subtitle (2s video + 5s subtitle in mkv->mkv; 2.9s subtitle in mp4->mp4;
      long mov_text -> mkv) must SUCCEED.
    - Output with ONLY audio truncated OR ONLY video truncated must STILL FAIL validation."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    out_dir = iso / "s1_out"
    out_dir.mkdir()

    def _run(args):
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args], capture_output=True, text=True)
        assert r.returncode == 0, f"Setup FFmpeg failed: {r.stderr}"

    # 1. Delayed audio (0.6s in MP4, MOV, TS; 2.0s in MP4) -> mp4, webm, mkv, remux
    for cont, delay in [("mp4", "0.6"), ("mov", "0.6"), ("ts", "0.6"), ("mp4", "2.0")]:
        src = iso / f"delayed_a_{delay}_{cont}.{cont}"
        _run([
            "-f", "lavfi", "-i", "testsrc=duration=2.0:size=160x120:rate=24",
            "-itsoffset", delay, "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", str(src),
        ])
        for prof, tcont in [("mp4", None), ("mkv", None), ("webm", None), ("remux", "mkv")]:
            j = jobs_mod.wait_job(
                conv_mod.enqueue_conversion(
                    src,
                    options={
                        "profile": prof,
                        "target_container": tcont,
                        "output_dir": str(out_dir),
                        "output_name": f"da_{delay}_{cont}_{prof}",
                        "allow_reencode": True,
                    },
                    auto_start=True,
                ),
                timeout=45.0,
            )
            assert j.status == "done", f"S1 delayed audio ({cont}, +{delay}s) -> {prof} failed: {j.error_message}"

    # 2. Delayed video (0.6s) -> mp4, mkv, webm
    src_dv = iso / "delayed_v_0.6.mp4"
    _run([
        "-itsoffset", "0.6", "-f", "lavfi", "-i", "testsrc=duration=2.0:size=160x120:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", str(src_dv),
    ])
    for prof in ("mp4", "mkv", "webm"):
        j = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src_dv,
                options={
                    "profile": prof,
                    "output_dir": str(out_dir),
                    "output_name": f"dv_{prof}",
                    "allow_reencode": True,
                },
                auto_start=True,
            ),
            timeout=45.0,
        )
        assert j.status == "done", f"S1 delayed video -> {prof} failed: {j.error_message}"

    # 3. Kept long subtitles:
    # 3a. 2s video + 5s subtitle in mkv -> mkv
    srt5 = iso / "sub5.srt"
    srt5.write_text("1\n00:00:00,000 --> 00:00:05,000\nLegenda longa 5s\n", encoding="utf-8")
    src_mkv_sub5 = iso / "vid2_sub5_keep.mkv"
    _run([
        "-f", "lavfi", "-i", "testsrc=duration=2.0:size=160x120:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
        "-i", str(srt5),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-c:s", "srt", str(src_mkv_sub5),
    ])
    j_mkv_sub = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            src_mkv_sub5,
            options={"profile": "mkv", "output_dir": str(out_dir), "output_name": "keep_sub5_mkv"},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_mkv_sub.status == "done", f"S1 mkv+5s sub -> mkv failed: {j_mkv_sub.error_message}"

    # 3b. 2s video + 2.9s mov_text subtitle in mp4 -> mp4 AND mp4 -> mkv
    srt29 = iso / "sub29.srt"
    srt29.write_text("1\n00:00:00,000 --> 00:00:02,900\nLegenda longa 2.9s\n", encoding="utf-8")
    src_mp4_sub29 = iso / "vid2_sub29.mp4"
    _run([
        "-f", "lavfi", "-i", "testsrc=duration=2.0:size=160x120:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
        "-i", str(srt29),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-c:s", "mov_text", str(src_mp4_sub29),
    ])
    for prof, tcont, oname in [("mp4", None, "keep_sub29_mp4"), ("remux", "mkv", "keep_sub29_mkv")]:
        j_s = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src_mp4_sub29,
                options={"profile": prof, "target_container": tcont, "output_dir": str(out_dir), "output_name": oname},
                auto_start=True,
            ),
            timeout=30.0,
        )
        assert j_s.status == "done", f"S1 mp4+2.9s sub -> {prof}/{tcont} failed: {j_s.error_message}"

    # 4. Truncated ONLY audio OR ONLY video MUST fail validation!
    ref_mp4 = _make_synthetic_mp4(iso / "ref2s.mp4", duration=2.0)
    ref_probe = mc.probe_media(ref_mp4)
    ref_plan = mc.plan_conversion(ref_probe, {"profile": "mp4", "allow_reencode": True})

    trunc_aud = iso / "trunc_audio_only.mp4"
    _run([
        "-f", "lavfi", "-i", "testsrc=duration=2.0:size=320x180:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac",
        str(trunc_aud),
    ])
    with pytest.raises(mc.MediaConversionError, match="Duração|áudio"):
        mc.validate_converted_output(trunc_aud, ref_probe, ref_plan)

    trunc_vid = iso / "trunc_video_only.mp4"
    _run([
        "-f", "lavfi", "-i", "testsrc=duration=1.0:size=320x180:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac",
        str(trunc_vid),
    ])
    with pytest.raises(mc.MediaConversionError, match="Duração|vídeo"):
        mc.validate_converted_output(trunc_vid, ref_probe, ref_plan)


def _measure_opus_channel_tones(webm_path: Path, candidate_freqs: list[int]) -> list[tuple[int | None, float]]:
    """Decode Opus audio from `webm_path` to s16le PCM and detect dominant tone per output channel via DFT."""
    import math
    import struct

    ffmpeg = mc.find_ffmpeg()
    probe = mc.probe_media(webm_path)
    out_a = probe["audio_streams"][0]
    nch = int(out_a["channels"])
    sr = int(out_a.get("sample_rate") or 48000)

    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(webm_path), "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"],
        capture_output=True,
        check=True,
    )
    raw = res.stdout
    total_frames = len(raw) // (2 * nch)
    start_f = min(total_frames // 3, 12000)
    win = min(2048, total_frames - start_f)
    detected: list[tuple[int | None, float]] = []
    for ch_i in range(nch):
        samples = [
            struct.unpack_from("<h", raw, (fi * nch + ch_i) * 2)[0] / 32768.0
            for fi in range(start_f, start_f + win)
        ]
        best_f: int | None = None
        best_mag = 0.0
        for f in candidate_freqs:
            w = 2.0 * math.pi * f / sr
            re_s = sum(x * math.cos(w * i) for i, x in enumerate(samples))
            im_s = sum(x * math.sin(w * i) for i, x in enumerate(samples))
            mag = math.hypot(re_s, im_s) / len(samples)
            if mag > best_mag:
                best_mag = mag
                best_f = f
        detected.append((best_f if best_mag > 0.01 else None, round(best_mag, 4)))
    return detected


def test_defect_r4_s2_opus_aformat_channel_routing_tones_and_undeclared_pcm(iso_conv):
    """S2:
    - Using MOV (PCM) with a distinct sine tone per input channel, verify via frequency analysis
      that Opus output places EVERY tone in the right speaker (never swapping LFE->FC or FC->BL).
    - Verify MKV with undeclared 3ch and 4ch PCM layouts converts cleanly to WebM (Opus).
    - Verify channel-count changes (e.g. 2.1->5.1, 4.0->5.1, 5.0->5.1, 6.0->7.1) are reported in
      suggest_operation, job log, and history details."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    out_dir = iso / "s2_out"
    out_dir.mkdir()

    freqs_pool = [300, 500, 700, 900, 1100, 1300, 1500, 1700]

    # (src_layout, expected_dst_layout, expected_out_channels, expected_freq_by_out_idx)
    # 5.1 order: 0=FL, 1=FR, 2=FC, 3=LFE, 4=BL, 5=BR
    # 7.1 order: 0=FL, 1=FR, 2=FC, 3=LFE, 4=BL, 5=BR, 6=SL, 7=SR
    # quad order: 0=FL, 1=FR, 2=BL, 3=BR
    cases = [
        ("2.1", "5.1", 6, {0: 300, 1: 500, 2: None, 3: 700, 4: None, 5: None}),
        ("3.1", "5.1", 6, {0: 300, 1: 500, 2: 700, 3: 900, 4: None, 5: None}),
        ("4.0", "5.1", 6, {0: 300, 1: 500, 2: 700, 3: None, 4: 900, 5: 900}),
        ("quad(side)", "quad", 4, {0: 300, 1: 500, 2: 700, 3: 900}),
        ("5.0", "5.1", 6, {0: 300, 1: 500, 2: 700, 3: None, 4: 900, 5: 1100}),
        ("5.1(side)", "5.1", 6, {0: 300, 1: 500, 2: 700, 3: 900, 4: 1100, 5: 1300}),
        ("6.0", "7.1", 8, {0: 300, 1: 500, 2: 700, 3: None, 4: 900, 5: 900, 6: 1100, 7: 1300}),
        ("6.1", "7.1", 8, {0: 300, 1: 500, 2: 700, 3: 900, 4: 1100, 5: 1100, 6: 1300, 7: 1500}),
        ("7.0", "7.1", 8, {0: 300, 1: 500, 2: 700, 3: None, 4: 900, 5: 1100, 6: 1300, 7: 1500}),
    ]

    for src_layout, dst_layout, dst_ch, expected_map in cases:
        in_ch = sum(1 for v in expected_map.values() if v is not None)
        # For layouts where BC splits into BL+BR (4.0, 6.0, 6.1), count unique input freqs
        in_freqs = sorted({v for v in expected_map.values() if v is not None})
        n_in = len(in_freqs)
        expr = "|".join(f"0.25*sin(2*PI*{f}*t)" for f in in_freqs)
        safe = src_layout.replace("(", "_").replace(")", "").replace(".", "_")
        src_mov = iso / f"tone_{safe}.mov"
        r = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=1.0:size=160x120:rate=24",
                "-f", "lavfi", "-i", f"aevalsrc={expr}:c={src_layout}:d=1.0:s=48000",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-c:a", "pcm_s16le", str(src_mov),
            ],
            capture_output=True, text=True,
        )
        assert r.returncode == 0, f"Setup MOV {src_layout} failed: {r.stderr}"

        sug = conv_mod.suggest_operation(src_mov, target_profile="webm")
        assert sug["compatible"] is True
        if n_in != dst_ch:
            assert sug.get("audio_channel_changes"), f"S2: suggest_operation must report channel change for {src_layout}->{dst_layout}"

        j = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src_mov,
                options={"profile": "webm", "output_dir": str(out_dir), "output_name": f"opus_{safe}", "allow_reencode": True},
                auto_start=True,
            ),
            timeout=45.0,
        )
        assert j.status == "done", f"S2 {src_layout}->WebM failed: {j.error_message}"
        out_p = Path(j.results[0]["output_file"])
        out_a = mc.probe_media(out_p)["audio_streams"][0]
        assert out_a["codec_name"] == "opus"
        assert out_a["channels"] == dst_ch
        assert out_a["channel_layout"] == dst_layout

        detected = _measure_opus_channel_tones(out_p, in_freqs)
        for ch_idx, exp_freq in expected_map.items():
            got_freq, got_mag = detected[ch_idx]
            assert got_freq == exp_freq, (
                f"S2 channel swap for {src_layout}->{dst_layout} at out_ch[{ch_idx}]: "
                f"expected {exp_freq}Hz, got {got_freq}Hz (mag={got_mag}), full={detected}"
            )

        if n_in != dst_ch:
            assert "canais" in (j.log_tail or "").lower()
            h = [x for x in list_history(operation="convert")["items"] if x["job_id"] == j.id][0]
            assert h["details"].get("audio_channel_changes"), f"S2: history details missing audio_channel_changes for {src_layout}"

    # Undeclared layout in MKV with 3ch and 4ch PCM -> WebM (Opus) must NOT fail with exit 234
    # (FFmpeg guesses 2.1 / 4.0 for them: every tone must survive, in a single consistent place).
    for nch, exp_map in [
        (3, {0: 300, 1: 500, 2: None, 3: 700, 4: None, 5: None}),
        (4, {0: 300, 1: 500, 2: 700, 3: None, 4: 900, 5: 900}),
    ]:
        expr = "|".join(f"0.2*sin(2*PI*{freqs_pool[i]}*t)" for i in range(nch))
        src_raw = iso / f"undeclared_{nch}ch.mkv"
        r = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=0.8:size=160x120:rate=24",
                "-f", "lavfi", "-i", f"aevalsrc={expr}:d=0.8:s=48000",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-c:a", "pcm_s16le", str(src_raw),
            ],
            capture_output=True, text=True,
        )
        assert r.returncode == 0, r.stderr
        assert mc.probe_media(src_raw)["audio_streams"][0]["channel_layout"] is None
        j = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                src_raw,
                options={"profile": "webm", "output_dir": str(out_dir), "output_name": f"undec_{nch}ch", "allow_reencode": True},
                auto_start=True,
            ),
            timeout=45.0,
        )
        assert j.status == "done", f"S2 undeclared {nch}ch MKV PCM -> WebM failed: {j.error_message}"
        out_p = Path(j.results[0]["output_file"])
        assert mc.probe_media(out_p)["audio_streams"][0]["channel_layout"] == "5.1"
        detected = _measure_opus_channel_tones(out_p, freqs_pool[:nch])
        assert {i: f for i, (f, _mag) in enumerate(detected)} == exp_map, f"undeclared {nch}ch: {detected}"


def test_defect_r4_s2_every_opus_layout_rule_matches_ffmpeg_or_is_refused(iso_conv):
    """S2: every layout rule targets a layout libopus keeps in place; layouts that would lose
    channels (cube) or that FFmpeg cannot
    convert (binaural) are refused with an explanation before FFmpeg; stereo 'downmix' still converts."""
    _tmp, _iso = iso_conv
    out = subprocess.run([mc.find_ffmpeg(), "-hide_banner", "-layouts"], capture_output=True, text=True).stdout
    known = {
        ln.split()[0]: ln.split()[1].count("+") + 1
        for ln in out.split("Standard channel layouts:")[1].splitlines()[2:]
        if len(ln.split()) == 2
    }

    def _plan(layout, channels):
        probe = {
            "path": "/x/a.mkv",
            "video_streams": [{"index": 0, "codec_name": "vp9"}],
            "audio_streams": [{"index": 1, "codec_name": "flac", "channels": channels, "channel_layout": layout}],
        }
        return mc.plan_conversion(
            probe, {"profile": "webm", "allow_reencode": True}, available_encoders={"libopus", "libvpx-vp9"}
        )

    refused = set()
    for layout, channels in known.items():
        try:
            plan = _plan(layout, channels)
        except mc.ConversionCompatibilityError as exc:
            assert str(channels) in str(exc)
            refused.add(layout)
            continue
        if layout in mc.OPUS_NATIVE_LAYOUTS:
            assert not [a for a in plan["codec_args"] if a.startswith("aformat")]
        else:
            assert f"aformat=channel_layouts={mc.OPUS_LAYOUT_REMAP[layout]}" in plan["codec_args"]
    assert {n for n in refused if known[n] <= 8} == {"cube", "binaural"}
    assert "downmix" not in refused


def test_defect_r4_s1_matroska_duration_tag_semantics_and_ffprobe_estimate(iso_conv):
    """S1 in Matroska:
    - FFprobe may report the CONTAINER length as the video stream duration; the DURATION tag wins.
    - MKVToolNix writes DURATION without the stream start offset (FFmpeg includes it), and tags may be
      stale: a mismatch is only final after reading the real packets.
    - A really truncated output is still refused in that case."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    out_dir = iso / "tag_out"
    out_dir.mkdir()

    def _run(args):
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args], capture_output=True, text=True)
        assert r.returncode == 0, f"Setup FFmpeg failed: {r.stderr}"

    base = _make_synthetic_mp4(iso / "tag_base.mp4", duration=2.0)
    lavf = iso / "lavf.mkv"
    _run(["-i", str(base), "-itsoffset", "2", "-i", str(base), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(lavf)])
    raw = lavf.read_bytes()
    patched = re.sub(rb"00:00:04\.0\d{8}", b"00:00:02.000000000", raw)
    assert patched != raw and len(patched) == len(raw)
    toolnix = iso / "toolnix.mkv"
    toolnix.write_bytes(patched)
    a = mc.probe_media(toolnix)["audio_streams"][0]
    assert a["duration"] == pytest.approx(2.0) and a["start_time"] > 1.5

    for prof in ("mp4", "webm", "mkv", "mp3"):
        j = jobs_mod.wait_job(
            conv_mod.enqueue_conversion(
                toolnix,
                options={
                    "profile": prof, "output_dir": str(out_dir), "output_name": f"tn_{prof}", "allow_reencode": True,
                },
                auto_start=True,
            ),
            timeout=45.0,
        )
        assert j.status == "done", f"MKVToolNix-style tag -> {prof} failed: {j.error_message}"

    probe = mc.probe_media(toolnix)
    plan = mc.plan_conversion(probe, {"profile": "mkv"})
    short = iso / "short.mkv"
    _run(["-i", str(lavf), "-t", "3", "-c", "copy", str(short)])
    with pytest.raises(mc.MediaConversionError, match="Duração"):
        mc.validate_converted_output(short, probe, plan)

    # Reading packets during validation must stay cancellable
    with pytest.raises(mc.ConversionCancelledError):
        mc.validate_converted_output(short, probe, plan, cancel_check=lambda: True)

    # FFprobe estimate: 0.6 s video + 2 s kept subtitle in MKV reports the video stream as ~2 s
    srt = iso / "est.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nM\n", encoding="utf-8")
    est = iso / "est.mkv"
    _run([
        "-f", "lavfi", "-i", "testsrc=duration=0.6:size=64x64:rate=8",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6", "-i", str(srt),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-c:s", "srt", str(est),
    ])
    assert mc.probe_media(est)["video_streams"][0]["duration"] == pytest.approx(0.65, abs=0.1)


def test_defect_r4_s3_cover_art_to_mov_discarded_and_validate_counts_sub_att_cover(iso_conv):
    """S3:
    - MP4 with cover art -> remux MOV must treat cover art as discarded (expected cover_art=0,
      requires_discard_confirmation=True) and succeed only with confirm_discard_streams=True.
    - validate_converted_output must reject outputs missing expected subtitle, attachment, or cover art."""
    _tmp, iso = iso_conv
    ffmpeg = mc.find_ffmpeg()
    cov = _make_cover_jpg(iso / "s3_cov.jpg")
    mp4_cov = iso / "s3_with_cov.mp4"
    assert subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1.0:size=160x120:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0",
            "-i", str(cov),
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:v:0",
            "-c:v:0", "libx264", "-pix_fmt:v:0", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
            str(mp4_cov),
        ],
        capture_output=True,
    ).returncode == 0
    out_dir = iso / "s3_out"
    out_dir.mkdir()

    # 1. suggest_operation for remux -> mov must report cover_art=0 and discarded attached_pic
    sug = conv_mod.suggest_operation(mp4_cov, target_profile="remux", target_container="mov")
    assert sug["expected_streams"]["cover_art"] == 0, f"S3: MOV cannot keep cover art, got {sug}"
    assert sug["requires_discard_confirmation"] is True
    assert any(d["type"] == "attached_pic" for d in sug["discarded_streams"])

    # Without confirmation -> refused
    j_ref = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            mp4_cov,
            options={"profile": "remux", "target_container": "mov", "output_dir": str(out_dir), "confirm_discard_streams": False},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_ref.status == "failed"

    # With confirmation -> succeeds
    j_ok = jobs_mod.wait_job(
        conv_mod.enqueue_conversion(
            mp4_cov,
            options={"profile": "remux", "target_container": "mov", "output_dir": str(out_dir), "confirm_discard_streams": True},
            auto_start=True,
        ),
        timeout=30.0,
    )
    assert j_ok.status == "done", f"S3 MP4+cover->MOV with confirm failed: {j_ok.error_message}"

    # 2. validate_converted_output MUST reject silent loss of subtitle, attachment, or cover art
    plain_mp4 = _make_synthetic_mp4(iso / "s3_plain.mp4", duration=1.0)
    plain_probe = mc.probe_media(plain_mp4)
    base_plan = mc.plan_conversion(plain_probe, {"profile": "mp4", "allow_reencode": True})

    plan_need_sub = {**base_plan, "selected_subtitles": [{"index": 2, "codec_name": "mov_text"}]}
    with pytest.raises(mc.MediaConversionError, match="legenda"):
        mc.validate_converted_output(plain_mp4, plain_probe, plan_need_sub)

    plan_need_att = {**base_plan, "selected_attachments": [{"index": 2, "type": "attachment", "codec_name": "ttf"}]}
    with pytest.raises(mc.MediaConversionError, match="anexo"):
        mc.validate_converted_output(plain_mp4, plain_probe, plan_need_att)

    plan_need_cov = {**base_plan, "selected_cover_art": [{"index": 2, "type": "attached_pic", "codec_name": "mjpeg"}]}
    with pytest.raises(mc.MediaConversionError, match="capa"):
        mc.validate_converted_output(plain_mp4, plain_probe, plan_need_cov)


def test_defect_r4_minor_error_summary_skips_generic_task_finished_lines():
    """Minor: _summarize_ffmpeg_error must skip generic lines like 'Task finished', 'Terminating thread',
    'Error sending frames', 'Could not open encoder before EOF', and 'Nothing was written' when a
    specific root-cause error line exists."""
    lines = [
        "[libopus @ 0x55aa] Invalid channel layout 4.0 for specified mapping family -1.",
        "[aost#0:1/libopus @ 0x55bb] Error while opening encoder - maybe incorrect parameters such as bit_rate, rate, width or height.",
        "[af#0:1 @ 0x55cc] Error sending frames to consumers: Invalid argument",
        "[af#0:1 @ 0x55cc] Task finished with error code: -22 (Invalid argument)",
        "[af#0:1 @ 0x55cc] Terminating thread with return code -22 (Invalid argument)",
        "[aost#0:1/libopus @ 0x55bb] Could not open encoder before EOF",
        "[out#0/webm @ 0x55dd] Nothing was written into output file, because at least one of its streams received no packets.",
        "Conversion failed!",
    ]
    summary = mc._summarize_ffmpeg_error(lines, 234)
    assert "Task finished" not in summary, f"Picked generic line: {summary!r}"
    assert "Terminating thread" not in summary, f"Picked generic line: {summary!r}"
    assert "Error sending frames" not in summary, f"Picked generic line: {summary!r}"
    assert "Could not open encoder before EOF" not in summary, f"Picked generic line: {summary!r}"
    assert "Nothing was written" not in summary, f"Picked generic line: {summary!r}"
    assert "Invalid channel layout 4.0" in summary, f"Did not pick specific cause: {summary!r}"


# ===========================================================================
# 7. EV-925 Review Defect Tests (REV-01 – REV-04) — must FAIL on v4, PASS on v5
# ===========================================================================


def _rev_source_and_cutter(iso: Path):
    """6 s H.264/AAC source + helper copying it with a cut applied to the second input only."""
    def _run(args):
        r = subprocess.run([mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", *map(str, args)], capture_output=True, text=True)
        assert r.returncode == 0, f"Setup FFmpeg failed: {r.stderr}"

    full = iso / "full.mp4"
    _run([
        "-f", "lavfi", "-i", "testsrc=duration=6:size=128x96:rate=20", "-f", "lavfi", "-i", "sine=duration=6",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "20", "-c:a", "aac", full,
    ])

    def cut(name: str, stream: str, *cut_args: str) -> Path:
        maps = ["-map", "0:v", "-map", "1:a"] if stream == "audio" else ["-map", "1:v", "-map", "0:a"]
        out = iso / name
        _run(["-i", full, *cut_args, "-i", full, *maps, "-copyts", "-c", "copy", out])
        return out

    return full, cut, _run


def test_defect_r5_rev01_missing_start_of_a_single_stream_is_refused(iso_conv):
    """REV-01: a stream that lost its first 2 s still ends on time; start and real length must be compared too."""
    _tmp, iso = iso_conv
    full, cut, _run = _rev_source_and_cutter(iso)
    probe = mc.probe_media(full)
    plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": "mkv"})
    mc.validate_converted_output(cut("good.mkv", "audio"), probe, plan)
    for stream, label in (("audio", "áudio"), ("video", "vídeo")):
        for when, args in (("start", ["-ss", "2"]), ("end", ["-t", "4"])):
            bad = cut(f"{stream}_{when}.mkv", stream, *args)
            with pytest.raises(mc.MediaConversionError, match=f"faixa de {label} #0"):
                mc.validate_converted_output(bad, probe, plan)

    # Content lost in the middle keeps start and end: the hole itself must be noticed, in any container ...
    for container in ("mkv", "mp4"):
        c_plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": container})
        for stream, label in (("a", "áudio"), ("v", "vídeo")):
            holed = iso / f"hole_{stream}.{container}"
            _run(["-i", full, "-map", "0", "-c", "copy", f"-bsf:{stream}", "noise=drop='between(pts*tb,2,4)'", holed])
            with pytest.raises(mc.MediaConversionError, match=f"faixa de {label} #0|FPS"):
                mc.validate_converted_output(holed, probe, c_plan)
    # ... and a hole that already exists in the source is not an error.
    h_probe = mc.probe_media(iso / "hole_a.mkv")
    h_plan = mc.plan_conversion(h_probe, {"profile": "remux", "target_container": "mp4"})
    _run(["-i", iso / "hole_a.mkv", "-c", "copy", iso / "hole_kept.mp4"])
    mc.validate_converted_output(iso / "hole_kept.mp4", h_probe, h_plan)

    # The opposite: a delay that exists in the source must be kept, and losing it is an error.
    late = iso / "late.mkv"
    _run(["-i", full, "-itsoffset", "2", "-i", full, "-map", "0:v", "-map", "1:a", "-c", "copy", late])
    late_probe = mc.probe_media(late)
    late_plan = mc.plan_conversion(late_probe, {"profile": "remux", "target_container": "mp4"})
    good, lost = iso / "late_ok.mp4", iso / "late_lost.mp4"
    _run(["-i", late, "-c", "copy", good])
    mc.validate_converted_output(good, late_probe, late_plan)
    _run(["-i", full, "-c", "copy", lost])
    with pytest.raises(mc.MediaConversionError, match="faixa de áudio #0"):
        mc.validate_converted_output(lost, late_probe, late_plan)


def test_defect_r5_rev02_output_metadata_cannot_hide_a_truncated_stream(iso_conv, monkeypatch):
    """REV-02: the output is measured by its packets, so a wrong DURATION tag changes nothing."""
    _tmp, iso = iso_conv
    full, cut, _run = _rev_source_and_cutter(iso)
    probe = mc.probe_media(full)
    plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": "mkv"})
    raw = cut("short.mkv", "audio", "-t", "4").read_bytes()
    forged_bytes = re.sub(rb"00:00:04\.0\d{8}", b"00:00:06.000000000", raw)
    assert forged_bytes != raw and len(forged_bytes) == len(raw)
    forged = iso / "forged.mkv"
    forged.write_bytes(forged_bytes)
    assert mc.probe_media(forged)["audio_streams"][0]["duration"] == pytest.approx(6.0)
    with pytest.raises(mc.MediaConversionError, match="faixa de áudio #0"):
        mc.validate_converted_output(forged, probe, plan)

    # If the packets cannot be read, the validator must not fall back to trusting the metadata.
    monkeypatch.setattr(mc, "probe_stream_timings", lambda *a, **k: None)
    with pytest.raises(mc.MediaConversionError, match="Não foi possível ler"):
        mc.validate_converted_output(forged, probe, plan)


def test_defect_r5_rev03_container_is_checked_by_content_not_extension(iso_conv):
    """REV-03: a file of another container with the expected extension must be refused."""
    _tmp, iso = iso_conv
    full, _cut, _run = _rev_source_and_cutter(iso)
    vp9 = iso / "vp9.webm"
    _run(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=8", "-c:v", "libvpx-vp9", vp9])
    m4a = iso / "only_audio.m4a"
    _run(["-i", full, "-map", "0:a", "-c", "copy", m4a])
    made = {}
    for container, src in (("mp4", full), ("mov", full), ("mkv", full), ("m4a", full), ("webm", vp9), ("mkv-vp9", vp9)):
        fmt = container.split("-")[0]
        made[container] = iso / f"real_{container}.{fmt}"
        _run(["-i", src, *(["-map", "0:a"] if fmt == "m4a" else []), "-c", "copy", made[container]])

    def check(content: str, wanted: str, src: Path):
        probe = mc.probe_media(src)
        plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": wanted})
        named = iso / f"{content}_as.{wanted}"
        shutil.copyfile(made[content], named)
        mc.validate_converted_output(named, probe, plan)

    for same, src in (("mp4", full), ("mov", full), ("mkv", full), ("m4a", full), ("webm", vp9)):
        check(same, same, src)
    for content, wanted, src in (
        ("mp4", "mkv", full), ("mkv", "mp4", full), ("mov", "mp4", full), ("mp4", "mov", full),
        ("mkv-vp9", "webm", vp9), ("webm", "mkv", vp9),
    ):
        with pytest.raises(mc.MediaConversionError, match="Contêiner inesperado"):
            check(content, wanted, src)
    with pytest.raises(mc.MediaConversionError, match="Contêiner inesperado"):
        probe = mc.probe_media(m4a)
        plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": "m4a"})
        as_mp4 = iso / "audio_mp4.m4a"
        _run(["-i", m4a, "-c", "copy", "-f", "mp4", as_mp4])
        mc.validate_converted_output(as_mp4, probe, plan)


# Copies whose data is identical (checked by _payload_hashes) but whose decoded length differs, also with plain
# FFmpeg 8.0.1: the container describes the encoder delay differently. Nothing is missing from the file.
#   mp3 -> mp4/mov: +815 samples, opus -> mp4: +648 (the encoder padding is no longer skipped);
#   mp3 -> mp3: -4096 (the Xing header written by FFmpeg tells players to skip 85 ms at 48 kHz).
FFMPEG_START_SKIP_DIFFERENCES = {("mp3", "mp4"), ("mp3", "mov"), ("mp3", "mp3"), ("opus", "mp4")}


def _payload_hashes(path: Path, audio_only: bool) -> list[str]:
    """MD5 of the encoded data of every stream, independent of how the container splits it."""
    r = subprocess.run(
        [mc.find_ffmpeg(), "-v", "error", "-i", str(path), *([] if audio_only else ["-map", "0:v"]), "-map", "0:a?",
         "-c", "copy", "-f", "streamhash", "-hash", "md5", "-"],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


COPY_VIDEO_CODECS = {
    "h264": "libx264 -pix_fmt yuv420p -preset ultrafast", "hevc": "libx265 -pix_fmt yuv420p -preset ultrafast",
    "mpeg4": "mpeg4", "mpeg2video": "mpeg2video", "mpeg1video": "mpeg1video", "mjpeg": "mjpeg -pix_fmt yuvj420p",
    "vp8": "libvpx", "vp9": "libvpx-vp9", "av1": "libsvtav1", "prores": "prores_ks", "ffv1": "ffv1",
    "theora": "libtheora", "msmpeg4v3": "msmpeg4", "wmv2": "wmv2", "flv1": "flv", "h263": "h263 -s 352x288",
    "huffyuv": "huffyuv", "rawvideo": "rawvideo -pix_fmt yuv420p",
}
COPY_AUDIO_CODECS = {
    "aac": "aac", "mp3": "libmp3lame", "mp2": "mp2", "ac3": "ac3", "eac3": "eac3", "opus": "libopus",
    "vorbis": "libvorbis", "flac": "flac", "alac": "alac", "dts": "dca -strict -2", "truehd": "truehd -strict -2",
    "wmav2": "wmav2", "adpcm_ms": "adpcm_ms", "adpcm_ima_wav": "adpcm_ima_wav",
    **{c: c for c in (
        "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_f64le", "pcm_u8", "pcm_s16be", "pcm_s24be",
        "pcm_mulaw", "pcm_alaw",
    )},
}


@pytest.mark.parametrize("container", ["mp4", "mov", "mkv", "webm", "mp3", "m4a", "wav", "flac"])
def test_defect_r5_rev04_copy_rules_match_real_ffmpeg_for_every_codec(iso_conv, container):
    """REV-04: for every codec x container, a plain 'ffmpeg -c copy' (not the app's table) tells the truth.

    - FFmpeg keeps codec and decoded content -> the app must accept it AND the real job must finish.
    - The app refuses -> FFmpeg must really fail, change the codec, or change the content."""
    _tmp, iso = iso_conv
    out_dir = iso / "copy_out"
    out_dir.mkdir()
    audio_only = container in ("mp3", "m4a", "wav", "flac")
    installed = mc.detect_encoders()
    carrier = COPY_VIDEO_CODECS["vp9" if container == "webm" else "h264"]
    cases = [] if audio_only else [("video", c, e) for c, e in COPY_VIDEO_CODECS.items()]
    cases += [("audio", c, e) for c, e in COPY_AUDIO_CODECS.items()]
    cases = [c for c in cases if c[2].split()[0] in installed]

    def prepare(case):
        kind, codec, enc = case
        src = iso / f"{kind}_{codec}.mkv"
        a_in = ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.8:sample_rate=48000"]
        v_in = ["-f", "lavfi", "-i", "testsrc=duration=0.8:size=176x144:rate=25"]
        if kind == "video":
            args = [*v_in, "-c:v", *enc.split()]
        elif audio_only:
            args = [*a_in, "-ac", "2", "-c:a", *enc.split()]
        else:
            args = [*v_in, *a_in, "-c:v", *carrier.split(), "-ac", "2", "-c:a", *enc.split()]
        r = subprocess.run([mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", *args, str(src)], capture_output=True, text=True)
        assert r.returncode == 0, f"Setup FFmpeg failed for {codec}: {r.stderr}"
        assert codec in {f[1] for f in _stream_facts(src)}, f"setup produced another codec for {codec}"
        return (codec, src, *_ffmpeg_can_copy(src, container, out_dir, audio_only=audio_only))

    with ThreadPoolExecutor(4) as pool:
        prepared = list(pool.map(prepare, cases))

    wrong, accepted, refused = [], set(), set()
    for codec, src, raw_ok, detail in prepared:
        sug = conv_mod.suggest_operation(src, target_profile="remux", target_container=container)
        if not sug["compatible"]:
            refused.add(codec)
            if raw_ok:
                wrong.append(f"{codec}: refused, but FFmpeg copies it")
            continue
        accepted.add(codec)
        jid = conv_mod.enqueue_conversion(
            src, options={"profile": "remux", "target_container": container, "output_dir": str(out_dir)}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        if job.status != "done":
            wrong.append(f"{codec}: accepted, but the job failed: {job.error_message} (oracle: {raw_ok} {detail})")
            continue
        # EV-928: what the app accepts must keep the content too, not only the codec name.
        out = Path(job.results[0]["output_file"])
        want, got = _stream_facts(src), _stream_facts(out)
        if audio_only:
            want = [f for f in want if f[0] == "audio"]
        if [f[1] for f in got] != [f[1] for f in want]:
            wrong.append(f"{codec}: codecs changed {want} -> {got}")
        elif _payload_hashes(out, audio_only) != _payload_hashes(src, audio_only):
            wrong.append(f"{codec}: the copied data is not the same")
        elif got != want and (codec, container) not in FFMPEG_START_SKIP_DIFFERENCES:
            wrong.append(f"{codec}: decoded content changed {want} -> {got}")
        elif got == want and (codec, container) in FFMPEG_START_SKIP_DIFFERENCES:
            wrong.append(f"{codec}: no longer needs its entry in FFMPEG_START_SKIP_DIFFERENCES")
    assert not wrong, f"{container}:\n" + "\n".join(wrong)
    # MKV takes every codec of the list; all other containers must refuse some.
    assert accepted and bool(refused) == (container != "mkv"), f"{container}: {accepted=}, {refused=}"


def test_defect_r5_rev04_uncommon_copy_is_allowed_with_a_playback_warning(iso_conv):
    """REV-04: AVI MPEG-4 + PCM -> MP4 by copy is allowed and warned; the MP4 profile still asks for H.264/AAC."""
    _tmp, iso = iso_conv
    avi = _make_synthetic_avi(iso / "old.avi", duration=1.0)
    sug = conv_mod.suggest_operation(avi, target_profile="remux", target_container="mp4")
    assert sug["compatible"] and sug["uses_copy"]
    assert any("pcm_s16le" in w and "players" in w for w in sug["playback_warnings"])

    usual = conv_mod.suggest_operation(avi, target_profile="mp4")
    assert usual["requires_reencode"] is True and usual["playback_warnings"] == []

    jid = conv_mod.enqueue_conversion(
        avi, options={"profile": "remux", "target_container": "mp4", "output_dir": str(iso / "w")}, auto_start=True,
    )
    job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
    assert job.status == "done", job.error_message
    assert _stream_facts(Path(job.results[0]["output_file"])) == _stream_facts(avi)
    assert "Aviso de reprodução" in (job.log_tail or "")
    details = list_history(operation="convert")["items"][0]["details"]
    assert details["playback_warnings"] == sug["playback_warnings"]

    common = _make_synthetic_mp4(iso / "common.mp4", duration=1.0)
    assert conv_mod.suggest_operation(common, target_profile="remux", target_container="mov")["playback_warnings"] == []


def test_defect_r5_short_clip_copy_is_not_refused_by_average_fps(iso_conv):
    """Found by the REV-04 oracle: MP4 may omit the last frame duration, so a 12-frame copy averages 27.3 fps
    instead of 25. One frame of slack is allowed; a real rate change in an equally short clip is still refused."""
    _tmp, iso = iso_conv
    src, good, slow = iso / "short.mkv", iso / "good.mp4", iso / "slow.mp4"
    base = [mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y"]
    lavfi = ["-f", "lavfi", "-i", "testsrc=size=64x64:rate=25"]
    subprocess.run([*base, *lavfi, "-frames:v", "12", "-c:v", "mpeg1video", str(src)], check=True)
    subprocess.run([*base, "-i", str(src), "-c", "copy", str(good)], check=True)
    subprocess.run([*base, "-f", "lavfi", "-i", "testsrc=size=64x64:rate=50:duration=0.48", "-c:v", "mpeg1video", str(slow)], check=True)
    probe = mc.probe_media(src)
    plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": "mp4"})
    assert mc.probe_media(good)["video_streams"][0]["avg_fps"] > 26.5
    mc.validate_converted_output(good, probe, plan)
    with pytest.raises(mc.MediaConversionError, match="FPS"):
        mc.validate_converted_output(slow, probe, plan)


def test_defect_r5_variable_rate_mkv_and_mpeg_program_stream_copy(iso_conv):
    """Found by the v5 regression hunt, present since v3:
    - MKV declares a nominal FPS for variable-rate video; the real rate comes from the source packets.
    - .mpg/.vob (DVD) leave timestamps out, which made the copy to MKV fail inside FFmpeg."""
    _tmp, iso = iso_conv
    base = [mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y"]
    v_in = ["-f", "lavfi", "-i", "testsrc=duration=4:size=64x64:rate=20"]
    a_in = ["-f", "lavfi", "-i", "sine=duration=4"]
    vfr, mpg, six = iso / "vfr.mkv", iso / "dvd.mpg", iso / "six.mp4"
    x264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac"]
    subprocess.run([*base, *v_in, *a_in, "-vf", "select='not(between(t,1,2.6))'", "-fps_mode", "vfr", *x264, str(vfr)], check=True)
    subprocess.run([*base, *v_in[:3], "testsrc=duration=4:size=64x64:rate=25", *a_in, "-c:v", "mpeg2video", "-c:a", "ac3", str(mpg)], check=True)
    for n, (src, opts) in enumerate((
        (vfr, {"profile": "mp4"}),
        (vfr, {"profile": "remux", "target_container": "mov"}),
        (mpg, {"profile": "remux", "target_container": "mkv"}),
        (mpg, {"profile": "remux", "target_container": "mp4"}),
    )):
        jid = conv_mod.enqueue_conversion(
            src, options={**opts, "allow_reencode": True, "output_dir": str(iso / "o"), "output_name": f"o{n}"}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        assert job.status == "done", f"{src.name} {opts}: {job.error_message}"
        if opts["profile"] == "remux":
            assert _stream_facts(Path(job.results[0]["output_file"])) == _stream_facts(src)

    # A real change of rate in the same variable-rate source is still refused
    subprocess.run([*base, "-i", str(vfr), "-r", "6", *x264, str(six)], check=True)
    probe = mc.probe_media(vfr)
    with pytest.raises(mc.MediaConversionError, match="FPS"):
        mc.validate_converted_output(six, probe, mc.plan_conversion(probe, {"profile": "mp4", "allow_reencode": True}))


# ===========================================================================
# 8. EV-928 Review Defect Tests — must FAIL on v5, PASS on v6
# ===========================================================================


@pytest.mark.parametrize("rate", ["2", "1", "0.5", "3", "10", "24000/1001"])
def test_defect_r6_slow_video_is_never_taken_for_lost_content(iso_conv, rate):
    """Regression of v5: the normal 0.5 s between frames of a 2 fps video became 0.5000000000000002 in MKV and
    was counted as a hole. Complete videos of any rate must convert, by copy and re-encoding."""
    _tmp, iso = iso_conv
    src = iso / "slow.mp4"
    subprocess.run([
        mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=duration=9:size=96x64:rate={rate}",
        "-f", "lavfi", "-i", "sine=duration=9", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", str(src),
    ], check=True)
    for n, opts in enumerate((
        {"profile": "remux", "target_container": "mkv"}, {"profile": "mkv"}, {"profile": "remux", "target_container": "mov"},
        {"profile": "webm"},
    )):
        jid = conv_mod.enqueue_conversion(
            src, options={**opts, "allow_reencode": True, "output_dir": str(iso / "o"), "output_name": f"o{n}"}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        assert job.status == "done", f"{rate} fps {opts}: {job.error_message}"


def test_defect_r6_lost_seconds_never_depends_on_rounding():
    """The hole rule itself, at every usual rate: timestamps rounded as in MKV (1 ms), MP4, or 10 ms and shifted
    by the encoder delay lose nothing; 2 s removed anywhere are always seen; a moved hole is a loss."""
    for fps in (0.5, 1, 2, 3, 5, 7.5, 10, 12.5, 15, 20, 23.976, 25, 29.97, 50, 60):
        times = [i / fps for i in range(int(40 * fps) + 1)]
        pauses = [t + (1.7 if t > 12 else 0.0) + (0.4 if t > 25 else 0.0) for t in times]
        for source in (times, pauses):
            for quantum in (1e-9, 0.001, 1 / 90000, 0.01):
                for shift in (0.0, 0.023, -0.04):
                    output = [round(t / quantum) * quantum + shift for t in source]
                    assert mc._lost_seconds(source, output) == 0.0, f"{fps=} {quantum=} {shift=}"
        gap = 2 + 3 / fps
        holed = [t for t in times if not 5 < t < 5 + gap]
        moved = [t for t in times if not 25 < t < 25 + gap]
        assert mc._lost_seconds(times, holed) > 1.5, fps
        assert mc._lost_seconds(holed, holed) == 0.0, fps
        assert mc._lost_seconds(holed, moved) > 1.5, fps


def test_defect_r6_copy_regrouped_by_the_container_is_not_a_loss(iso_conv):
    """WAV joins two WMA blocks per packet and PCM is split at will: fewer packets, same data. PCM with a quarter
    of its data missing is still refused."""
    _tmp, iso = iso_conv
    base = [mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y"]
    for codec, ext in (("wmav2", "wma"), ("pcm_s16le", "mkv"), ("adpcm_ms", "avi")):
        src = iso / f"{codec}.{ext}"
        subprocess.run([*base, "-f", "lavfi", "-i", "sine=duration=5", "-c:a", codec, str(src)], check=True)
        jid = conv_mod.enqueue_conversion(
            src, options={"profile": "remux", "target_container": "wav", "output_dir": str(iso / "o")}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        assert job.status == "done", f"{codec}: {job.error_message}"
        assert _payload_hashes(Path(job.results[0]["output_file"]), True) == _payload_hashes(src, True)
    src, bad = iso / "pcm_s16le.mkv", iso / "bad.mkv"
    subprocess.run([*base, "-i", str(src), "-c", "copy", "-bsf:a", "noise=drop='not(mod(n,4))*gt(n,0)'", str(bad)], check=True)
    probe = mc.probe_media(src)
    plan = {**mc.plan_conversion(probe, {"profile": "remux", "target_container": "wav"}), "target_container": "mkv"}
    with pytest.raises(mc.MediaConversionError, match="não preservou"):
        mc.validate_converted_output(bad, probe, plan)


def test_defect_r6_scattered_losses_and_moved_holes_are_refused(iso_conv):
    """Many losses under 0.5 s, every second packet missing, or a hole in another place: start, end and length
    are right in all of them."""
    _tmp, iso = iso_conv
    full = iso / "full.mp4"

    def _run(*args):
        r = subprocess.run([mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", *map(str, args)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    _run("-f", "lavfi", "-i", "testsrc=duration=8:size=128x96:rate=20", "-f", "lavfi", "-i", "sine=duration=8",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "20", "-c:a", "aac", full)

    def drop(name: str, stream: str, expr: str) -> Path:
        out = iso / name
        _run("-i", full, "-map", "0", "-c", "copy", f"-bsf:{stream}", f"noise=drop='{expr}'", out)
        return out

    for container in ("mkv", "mp4"):
        for stream, label in (("a", "áudio"), ("v", "vídeo")):
            early = drop(f"early_{stream}.{container}", stream, "between(pts*tb,2,4)")
            late = drop(f"late_{stream}.{container}", stream, "between(pts*tb,4,6)")
            scattered = drop(f"scattered_{stream}.{container}", stream, "lt(mod(pts*tb,1),0.35)*between(pts*tb,1,7)")
            alternate = drop(f"alternate_{stream}.{container}", stream, "mod(n,2)")
            for src, bad in ((full, scattered), (full, alternate), (early, late)):
                probe = mc.probe_media(src)
                plan = mc.plan_conversion(probe, {"profile": "remux", "target_container": container})
                with pytest.raises(mc.MediaConversionError, match=f"faixa de {label} #0|FPS"):
                    mc.validate_converted_output(bad, probe, plan)
            probe = mc.probe_media(early)
            kept = iso / f"kept_{stream}.{container}"
            _run("-i", early, "-map", "0", "-c", "copy", kept)
            mc.validate_converted_output(
                kept, probe, mc.plan_conversion(probe, {"profile": "remux", "target_container": container})
            )


@pytest.mark.parametrize("seconds", ["0.8", "3.2", "9.8"])
def test_defect_r6_alac_copy_keeps_the_end(iso_conv, seconds):
    """MKV does not store the duration of the last ALAC packets: copied to MP4/MOV/M4A, the end was not played."""
    _tmp, iso = iso_conv
    src = iso / "noise.mkv"
    subprocess.run([
        mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=8",
        "-f", "lavfi", "-i", f"anoisesrc=seed=44:r=44100:d={seconds}", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-ac", "2", "-c:a", "alac", str(src),
    ], check=True)
    for container in ("m4a", "mov", "mp4"):
        jid = conv_mod.enqueue_conversion(
            src, options={"profile": "remux", "target_container": container, "output_dir": str(iso / "o")}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        assert job.status == "done", f"{container}: {job.error_message}"
        assert _stream_facts(Path(job.results[0]["output_file"]))[-1] == _stream_facts(src)[-1], container


@pytest.mark.parametrize("seconds", ["1.03", "1.123", "1.53", "9.8"])
def test_defect_r7_alac_at_8_khz_converts_and_states_its_real_duration(iso_conv, seconds):
    """At 8 kHz an ALAC packet lasts 0.512 s, more than the tolerance: the last one is measured, not presumed."""
    _tmp, iso = iso_conv
    base = [mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"anoisesrc=seed=32:r=8000:d={seconds}"]
    video = ["-f", "lavfi", "-i", "testsrc=duration=2:size=96x64:rate=25", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    sound, movie, mov = iso / "sound.mkv", iso / "movie.mkv", iso / "movie.mov"
    for path, extra in ((sound, []), (movie, video), (mov, video)):
        subprocess.run([*base, *extra, "-ac", "2", "-c:a", "alac", str(path)], check=True)
    remux = {"profile": "remux"}
    for n, (src, opts) in enumerate((
        (sound, {**remux, "target_container": "m4a"}), (movie, {**remux, "target_container": "mp4"}),
        (movie, {**remux, "target_container": "mov"}), (mov, {**remux, "target_container": "mkv"}),
        (movie, {"profile": "mp4"}), (sound, {"profile": "mp3"}),
    )):
        jid = conv_mod.enqueue_conversion(
            src, options={**opts, "allow_reencode": True, "output_dir": str(iso / "o"), "output_name": f"o{n}"}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        assert job.status == "done", f"{src.name} {opts}: {job.error_message}"
        out = Path(job.results[0]["output_file"])
        if opts["profile"] == "remux":
            assert _stream_facts(out)[-1] == _stream_facts(src)[-1], opts
            index = mc.probe_media(out)["audio_streams"][0]["index"]
            assert mc.probe_stream_timings(out)[index].end == pytest.approx(float(seconds), abs=0.01), opts


def test_defect_r6_video_trimmed_without_reencoding_converts_except_to_mkv_copy(iso_conv):
    """A cut made without re-encoding hides the start (edit list), keyframe included: re-encoding and MP4/MOV
    copies follow the cut; the copy to MKV would show the hidden part and is refused."""
    _tmp, iso = iso_conv
    src, cut = iso / "whole.mp4", iso / "cut.mp4"
    base = [mc.find_ffmpeg(), "-nostdin", "-v", "error", "-y"]
    subprocess.run([
        *base, "-f", "lavfi", "-i", "testsrc=duration=6:size=96x64:rate=24", "-f", "lavfi", "-i", "sine=duration=6",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "48", "-c:a", "aac", str(src),
    ], check=True)
    subprocess.run([*base, "-ss", "1.3", "-t", "4", "-i", str(src), "-c", "copy", str(cut)], check=True)
    for n, (opts, status) in enumerate((
        ({"profile": "webm"}, "done"), ({"profile": "mp4"}, "done"), ({"profile": "mp3"}, "done"),
        ({"profile": "remux", "target_container": "mov"}, "done"),
        ({"profile": "remux", "target_container": "mkv"}, "failed"),
    )):
        jid = conv_mod.enqueue_conversion(
            cut, options={**opts, "allow_reencode": True, "output_dir": str(iso / "o"), "output_name": f"o{n}"}, auto_start=True,
        )
        job = jobs_mod.wait_job(jid, timeout=45.0, poll=0.05)
        assert job.status == status, f"{opts}: {job.status} {job.error_message}"
    assert "Duração" in job.error_message
