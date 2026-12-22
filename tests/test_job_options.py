"""Tests for per-job frozen options (contract section 4)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import app.jobs as jobs_mod
from config import Config, DATA_DIR_ENV_VAR
from core.worker import TranscriberWorker
from database import add_video, get_history, init_database, set_setting


@pytest.fixture
def iso_opts(tmp_path, monkeypatch):
    iso = tmp_path / "iso_opts"
    iso.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(iso))
    Config._instance = None
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    init_database()
    yield tmp_path, iso
    jobs_mod.stop_worker_loop(timeout=2.0)
    jobs_mod.set_process_function(None)
    Config._instance = None


# ===========================================================================
# DEFECT TESTS (fail on pre-QT-02B snapshot by behavior, pass after QT-02B)
# ===========================================================================


def test_defect_changing_global_settings_after_enqueue_does_not_affect_job_execution(iso_opts, tmp_path):
    """Contract section 4: changing preferences after enqueue (GUI/CLI/API) must NOT alter
    the effective config used when the job executes."""
    model_a = tmp_path / "model_a.bin"
    model_b = tmp_path / "model_b.bin"
    model_a.write_bytes(b"MODEL_A_DATA")
    model_b.write_bytes(b"MODEL_B_DATA_LONGER")

    out_a = iso_opts[1] / "out_a"
    out_b = iso_opts[1] / "out_b"
    out_a.mkdir()
    out_b.mkdir()

    # Initial global settings at enqueue time
    set_setting("whisper_language", "en")
    set_setting("whisper_model", str(model_a))
    set_setting("whisper_use_gpu", "0")
    set_setting("whisper_threads", "2")
    set_setting("whisper_beam_size", "3")
    set_setting("whisper_best_of", "2")
    set_setting("whisper_vad_enabled", "0")
    set_setting("whisper_max_context", "12")
    set_setting("whisper_suppress_nst", "0")
    set_setting("asr_audio_preprocess", "light")
    set_setting("keep_audio", "1")
    set_setting("keep_video", "1")
    set_setting("video_download_best_quality", "1")
    set_setting("audio_download_best_quality", "1")
    set_setting("use_streaming_pipeline", "1")
    set_setting("output_dir", str(out_a))

    # Enqueue via create_job (used by CLI, API, and local file in GUI)
    jid = jobs_mod.create_job(path=str(tmp_path / "sample.wav"), auto_start=False)

    # Now mutate EVERY global setting before execution
    set_setting("whisper_language", "es")
    set_setting("whisper_model", str(model_b))
    set_setting("whisper_use_gpu", "1")
    set_setting("whisper_threads", "8")
    set_setting("whisper_beam_size", "5")
    set_setting("whisper_best_of", "5")
    set_setting("whisper_vad_enabled", "1")
    set_setting("whisper_max_context", "0")
    set_setting("whisper_suppress_nst", "1")
    set_setting("asr_audio_preprocess", "speech")
    set_setting("keep_audio", "0")
    set_setting("keep_video", "0")
    set_setting("video_download_best_quality", "0")
    set_setting("audio_download_best_quality", "0")
    set_setting("use_streaming_pipeline", "0")
    set_setting("output_dir", str(out_b))

    # Machine-specific paths MUST follow current global settings (NOT frozen)
    set_setting("ffmpeg_path", "/custom/ffmpeg-new")
    set_setting("whisper_cli", "/custom/whisper-new")

    job = jobs_mod.get_job(jid)
    worker = TranscriberWorker(lambda *a: None, lambda *a: None, lambda *a: None)
    worker.job_options = dict(job.options or {})
    worker.contract_version = job.contract_version
    worker.asr_audio_preprocess = (job.options or {}).get("asr_audio_preprocess")

    cfg = worker._get_current_config()
    assert cfg["whisper_language"] == "en"
    assert cfg["whisper_model"] == str(model_a)
    assert cfg["whisper_use_gpu"] is False
    assert cfg["whisper_threads"] == 2
    assert cfg["whisper_beam_size"] == 3
    assert cfg["whisper_best_of"] == 2
    assert cfg["whisper_vad_enabled"] is False
    assert cfg["whisper_max_context"] == 12
    assert cfg["whisper_suppress_nst"] is False
    assert cfg["asr_audio_preprocess"] == "light"
    assert cfg["keep_audio"] is True
    assert cfg["keep_video"] is True
    assert cfg["video_download_best_quality"] is True
    assert cfg["audio_download_best_quality"] is True
    assert cfg["use_streaming_pipeline"] is True
    assert cfg["output_dir"] == str(out_a)
    # Machine paths are NOT frozen
    assert cfg["ffmpeg_path"] == "/custom/ffmpeg-new"
    assert cfg["whisper_cli"] == "/custom/whisper-new"


# ===========================================================================
# NEW CONTRACT TESTS (app/job_options.py validation, model, device, cookies)
# ===========================================================================


def test_new_validation_rejects_unknown_and_unsupported_options(iso_opts):
    from app.job_options import JobOptionsError, validate_transcribe_options

    # Unknown / non-freezable machine keys
    for bad in (
        {"unknown_key": 1},
        {"ffmpeg_path": "/usr/bin/ffmpeg"},
        {"whisper_cli": "/usr/bin/whisper"},
        {"ollama_url": "http://localhost:11434"},
        {"notifications_enabled": True},
    ):
        with pytest.raises(JobOptionsError):
            validate_transcribe_options(bad)

    # Unsupported options (invalid text_source, malformed gpu:N) and incomplete browser session
    for unsup in (
        {"text_source": "captions"},
        {"device": "gpu:"},
        {"device": "gpu:-1"},
        {"device": "gpu:01"},
        {"device": "cuda"},
        {"cookie_source": "browser"},
        {"browser_name": "firefox"},
        {"cookie_source": "browser", "browser_name": "netscape"},
    ):
        with pytest.raises(JobOptionsError):
            validate_transcribe_options(unsup)

    assert validate_transcribe_options({"device": "GPU:1"}) == {"device": "gpu:1"}

    # Invalid types / bounds
    with pytest.raises(JobOptionsError):
        validate_transcribe_options({"threads": -1})
    with pytest.raises(JobOptionsError):
        validate_transcribe_options({"beam_size": 0})
    with pytest.raises(JobOptionsError):
        validate_transcribe_options({"on_duplicate": "overwrite"})


def test_new_missing_or_modified_frozen_model_fails_clearly(iso_opts, tmp_path, monkeypatch):
    model = tmp_path / "frozen.bin"
    model.write_bytes(b"ORIGINAL_MODEL_BYTES")
    set_setting("whisper_model", str(model))
    set_setting("whisper_use_gpu", "0")

    jid = jobs_mod.create_job(path=str(tmp_path / "a.wav"), auto_start=False)
    job = jobs_mod.get_job(jid)

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF" + b"\x00" * 40)
    vid = add_video(str(wav), title="a")
    monkeypatch.setattr("core.worker.AudioProcessor.get_wav_duration", lambda self, _p: 3.0)

    # 1. Modify model size -> clear error, no silent swap
    model.write_bytes(b"MODIFIED_MODEL_BYTES_DIFFERENT_SIZE")
    logs1 = []
    w1 = TranscriberWorker(logs1.append, lambda *a: None, lambda *a: None)
    w1.job_options = dict(job.options)
    w1.contract_version = 2
    res1 = w1._run_transcription(str(wav), str(iso_opts[1]), vid, "h1", time.perf_counter(), w1._get_current_config())
    assert res1 == "failed"
    assert "alterado" in (w1.last_error or "").lower()

    # 2. Delete model -> clear error
    model.unlink()
    logs2 = []
    w2 = TranscriberWorker(logs2.append, lambda *a: None, lambda *a: None)
    w2.job_options = dict(job.options)
    w2.contract_version = 2
    res2 = w2._run_transcription(str(wav), str(iso_opts[1]), vid, "h2", time.perf_counter(), w2._get_current_config())
    assert res2 == "failed"
    assert "ausente" in (w2.last_error or "").lower()


def test_new_device_auto_retries_once_on_cpu_for_gpu_error_and_respects_device_required(
    iso_opts, tmp_path, monkeypatch
):
    model = tmp_path / "m.bin"
    model.write_bytes(b"M")
    wav = tmp_path / "d.wav"
    wav.write_bytes(b"RIFF" + b"\x00" * 40)
    vid = add_video(str(wav), title="d")
    monkeypatch.setattr("core.worker.AudioProcessor.get_wav_duration", lambda self, _p: 2.0)

    calls = []

    class FakeTranscriber:
        last_segments = []
        backend = "CPU"

        def __init__(self, *a, use_gpu=False, **kw):
            self.use_gpu = use_gpu
            self.last_error = None

        def transcribe(self, audio_path, output_dir, duration=None):
            calls.append(self.use_gpu)
            if self.use_gpu:
                self.last_error = "ggml_backend_cuda: CUDA out of memory"
                return None
            out = Path(output_dir) / "out.txt"
            out.write_text("ok on cpu", encoding="utf-8")
            return str(out)

    monkeypatch.setattr("core.worker.Transcriber", FakeTranscriber)
    set_setting("whisper_model", str(model))
    set_setting("whisper_use_gpu", "1")

    # 1. device=auto, device_required=False -> retries ONCE on CPU and succeeds
    jid1 = jobs_mod.create_job(
        path=str(wav), options={"device": "auto", "device_required": False}, auto_start=False
    )
    j1 = jobs_mod.get_job(jid1)
    logs1 = []
    w1 = TranscriberWorker(logs1.append, lambda *a: None, lambda *a: None)
    w1.job_options = dict(j1.options)
    w1.contract_version = 2
    res1 = w1._run_transcription(str(wav), str(iso_opts[1]), vid, "h_gpu1", time.perf_counter(), w1._get_current_config())
    assert res1 == "success"
    assert calls == [True, False]
    assert any("cpu" in l.lower() for l in logs1)

    # 2. device=auto, device_required=True -> stops with error, NO CPU retry
    calls.clear()
    jid2 = jobs_mod.create_job(
        path=str(wav), options={"device": "auto", "device_required": True}, auto_start=False
    )
    j2 = jobs_mod.get_job(jid2)
    logs2 = []
    w2 = TranscriberWorker(logs2.append, lambda *a: None, lambda *a: None)
    w2.job_options = dict(j2.options)
    w2.contract_version = 2
    res2 = w2._run_transcription(str(wav), str(iso_opts[1]), vid, "h_gpu2", time.perf_counter(), w2._get_current_config())
    assert res2 == "failed"
    assert calls == [True]
    assert "device_required" in (w2.last_error or "").lower()

    # 3. Media error (not GPU) -> NO CPU retry even when device_required=False
    calls.clear()

    class MediaErrorTranscriber(FakeTranscriber):
        def transcribe(self, audio_path, output_dir, duration=None):
            calls.append(self.use_gpu)
            self.last_error = "failed to read wav file: invalid wav header"
            return None

    monkeypatch.setattr("core.worker.Transcriber", MediaErrorTranscriber)
    w3 = TranscriberWorker(lambda *a: None, lambda *a: None, lambda *a: None)
    w3.job_options = dict(j1.options)
    w3.contract_version = 2
    res3 = w3._run_transcription(str(wav), str(iso_opts[1]), vid, "h_gpu3", time.perf_counter(), w3._get_current_config())
    assert res3 == "failed"
    assert calls == [True]


def test_new_cookies_sanitized_from_responses_and_missing_file_never_falls_back(iso_opts, tmp_path):
    secret_cookie = tmp_path / "my_secret_cookies_file.txt"
    secret_cookie.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET_TOKEN_XYZ\n", encoding="utf-8")
    set_setting("cookies_path", str(secret_cookie))

    jid = jobs_mod.create_job(url="https://example.com/v1", auto_start=False)
    job = jobs_mod.get_job(jid)
    assert job.options.get("cookie_source") == "file"
    assert job.options.get("cookie_path") == str(secret_cookie)

    # to_dict() (used by CLI and API) MUST NOT leak cookie_path or cookie content
    dumped = json.dumps(job.to_dict())
    assert "my_secret_cookies_file.txt" not in dumped
    assert "cookie_path" not in (job.to_dict().get("options") or {})
    assert "SECRET_TOKEN_XYZ" not in dumped

    # Delete chosen cookie file and place a fallback cookies.txt in cwd -> MUST warn and NOT use fallback
    secret_cookie.unlink()
    other_cookie = tmp_path / "other_cookies.txt"
    other_cookie.write_text("# other\n", encoding="utf-8")
    set_setting("cookies_path", str(other_cookie))

    logs = []
    w = TranscriberWorker(logs.append, lambda *a: None, lambda *a: None)
    w.job_options = dict(job.options)
    w.contract_version = 2
    cfg = w._get_current_config()
    assert cfg["cookies_path"] is None
    assert any("cookies" in l.lower() for l in logs)
    assert all("my_secret_cookies_file.txt" not in l for l in logs)
