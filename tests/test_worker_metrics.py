"""Unit tests for worker summary logging and Whisper speed vs total history time."""

from pathlib import Path

from core.worker import TranscriberWorker


def test_processar_lista_logs_single_resumo(monkeypatch):
    logs = []
    worker = TranscriberWorker(
        log_callback=logs.append,
        progress_callback=lambda _d: None,
        complete_callback=lambda: None,
    )

    monkeypatch.setattr(worker, "_get_current_config", lambda: {"cookies_path": None})
    monkeypatch.setattr("core.url_resolver.expand_input_urls", lambda urls, **_kw: list(urls))
    monkeypatch.setattr(worker, "processar_url", lambda _url: "success")
    monkeypatch.setattr(worker, "_notify", lambda *_a, **_kw: None)

    summary = worker.processar_lista(["https://example.com/1", "https://example.com/2"])

    assert summary["success"] == 2
    resumo_lines = [line for line in logs if "RESUMO:" in line]
    assert len(resumo_lines) == 1


def test_whisper_speed_excludes_slow_download_and_history_keeps_total_time(monkeypatch, tmp_path):
    logs = []
    progress_events = []
    history_calls = []

    audio_path = tmp_path / "audio.wav"
    audio_path.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    txt_path = tmp_path / "audio.wav.txt"
    txt_path.write_text("texto transcrito de teste", encoding="utf-8")

    # Simulate a slow download: start_time was at t=1000.0, transcription begins at t=1100.0
    # and finishes at t=1102.0 (2s transcription for a 20s audio -> 10.00x realtime; total=102s).
    clock_values = iter([1100.0, 1102.0, 1102.0])

    def fake_perf_counter():
        return next(clock_values)

    class FakeAudioProcessor:
        def __init__(self, **_kw):
            pass

        def get_wav_duration(self, _path):
            return 20.0

    class FakeTranscriber:
        def __init__(self, **_kw):
            self.last_segments = [{"start": 0.0, "end": 20.0, "text": "texto transcrito de teste"}]
            self.last_error = None

        def transcribe(self, _audio_path, _output_dir, duration=None):
            assert duration == 20.0
            return str(txt_path)

    def fake_save_transcription(*_a, **_kw):
        return 42

    def fake_add_history(*args, **kwargs):
        history_calls.append((args, kwargs))

    monkeypatch.setattr("core.worker.time.perf_counter", fake_perf_counter)
    monkeypatch.setattr("core.worker.AudioProcessor", FakeAudioProcessor)
    monkeypatch.setattr("core.worker.Transcriber", FakeTranscriber)
    monkeypatch.setattr("core.worker.save_transcription", fake_save_transcription)
    monkeypatch.setattr("core.worker.add_history", fake_add_history)

    worker = TranscriberWorker(
        log_callback=logs.append,
        progress_callback=progress_events.append,
        complete_callback=lambda: None,
    )
    cfg = {
        "whisper_cli": "whisper-cli",
        "whisper_model": str(tmp_path / "ggml-small.bin"),
        "whisper_language": "portuguese",
        "whisper_threads": 0,
        "whisper_beam_size": 1,
        "whisper_best_of": 1,
        "whisper_use_gpu": True,
        "keep_audio": True,
        "keep_video": False,
        "ffmpeg_path": "ffmpeg",
    }

    result = worker._run_transcription(
        str(audio_path),
        str(tmp_path),
        video_db_id=7,
        audio_hash="abc123",
        start_time=1000.0,
        cfg=cfg,
    )

    assert result == "success"

    nerd_tr = [
        ev for ev in progress_events
        if isinstance(ev, dict) and ev.get("stage") == "nerd_transcription"
    ]
    assert len(nerd_tr) == 2
    assert nerd_tr[0]["speed"] == "calculando..."
    assert nerd_tr[1]["speed"] == "10.00x realtime"
    assert nerd_tr[1]["processing_time"] == "2.0s"

    assert len(history_calls) == 1
    assert history_calls[0][1]["processing_time_seconds"] == 102.0
